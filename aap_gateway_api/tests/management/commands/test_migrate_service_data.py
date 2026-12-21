"""Tests for Command class itself: handle, _process_all_services, _report_migration_summary,
add_arguments, _warn_ignored_flags.

These tests mock the mixin methods and focus on the command orchestration logic.
"""

import uuid
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from aap_gateway_api.management.commands.migrate_service_data import Command as MigrateCommand
from aap_gateway_api.models.service_type import DefaultServiceType
from aap_gateway_api.tests.management.commands._migrate_service_data.conftest import setup_basic_service_client_mocks, setup_empty_assignment_mocks


@pytest.fixture(autouse=True)
def reset_migration_flag():
    """Ensure the MigrateServiceDataHasRan flag is False before each test."""
    from aap_gateway_api.models.migrate_data import MigrateServiceDataHasRan

    MigrateServiceDataHasRan.mark_migration_not_completed()


def test_warn_ignored_flags_only_when_present(capsys):
    """Test that _warn_ignored_flags only emits warnings for flags actually present in options."""
    cmd = MigrateCommand()

    cmd._warn_ignored_flags({"api_slug": "test-slug", "merge_teams": True, "merge_organizations": True})
    captured = capsys.readouterr()
    assert "Warning: --api-slug flag is ignored" in captured.err
    assert "Warning: --merge-teams flag is ignored" in captured.err
    assert "Warning: --merge-organizations flag is ignored" in captured.err

    cmd._warn_ignored_flags({})
    captured = capsys.readouterr()
    assert "Warning:" not in captured.err


def test_service_type_order_includes_metrics():
    """Validate that METRICS is present in SERVICE_TYPE_ORDER — the core fix for AAP-80948."""
    assert DefaultServiceType.METRICS.value in MigrateCommand.SERVICE_TYPE_ORDER


@pytest.mark.django_db(transaction=True)
def test_service_processing_order(
    admin_user,
    capsys,
    service_api_route_controller,
    service_api_route_hub,
    service_api_route_eda,
    patched_resource_client,
):
    """Test that services are processed in exact order: controller, hub, eda"""

    with (
        patch('aap_gateway_api.utils.resources_client.GWResourceAPIClient') as mock_client_class,
        patch('aap_gateway_api.management.commands.migrate_service_data.Command.load_types_and_permissions'),
    ):
        mock_client = Mock()
        mock_client.get_service_metadata.side_effect = Exception("Test order tracking")
        mock_client_class.return_value = mock_client

        with pytest.raises(CommandError):
            call_command("migrate_service_data", username=admin_user.username)

        captured = capsys.readouterr()
        output_lines = captured.out.split('\n')

        processing_lines = [line for line in output_lines if "Processing service:" in line]

        assert len(processing_lines) == 3, output_lines
        assert service_api_route_controller.service_cluster.service_type.name == "controller"
        assert service_api_route_hub.service_cluster.service_type.name == "hub"
        assert service_api_route_eda.service_cluster.service_type.name == "eda"

        assert service_api_route_controller.api_slug in processing_lines[0]
        assert service_api_route_hub.api_slug in processing_lines[1]
        assert service_api_route_eda.api_slug in processing_lines[2]


@pytest.mark.django_db(transaction=True)
def test_migration_error_handling_and_summary(
    admin_user,
    capsys,
    service_api_route_controller,
    service_api_route_hub,
    patched_resource_client,
    system_user,
):
    """Test error handling and migration summary for mixed success/failure scenarios"""

    with (
        patch('aap_gateway_api.utils.resources_client.GWResourceAPIClient') as mock_client_class,
        patch('aap_gateway_api.utils.jwt_token.create_signed_jwt') as mock_jwt,
        patch('aap_gateway_api.utils.jwt_token.get_jwt_rsa_key') as mock_key,
        patch('aap_gateway_api.management.commands.migrate_service_data.Command.load_types_and_permissions'),
    ):
        from requests.exceptions import HTTPError

        mock_jwt.return_value = 'fake-jwt-token'
        mock_key.return_value = 'fake-key'

        def mock_client_factory(service_api, *args, **kwargs):
            mock_client = Mock()
            mock_client.service = service_api
            mock_client.user = admin_user

            if service_api.service_cluster.service_type.name == "controller":
                mock_client.get_service_metadata.return_value.json.return_value = {
                    "service_id": str(uuid.uuid4()),
                    "service_type": "controller",
                }
                mock_client.list_resources.return_value.json.return_value = {
                    "count": 0,
                    "results": [],
                }
                setup_empty_assignment_mocks(mock_client)
            else:
                mock_client.get_service_metadata.side_effect = HTTPError("Mock HTTP error")
            return mock_client

        mock_client_class.side_effect = mock_client_factory

        with pytest.raises(CommandError) as exc_info:
            call_command("migrate_service_data", username=admin_user.username)

        error_message = str(exc_info.value)
        assert "Migration failed" in error_message
        assert service_api_route_hub.api_slug in error_message

        captured = capsys.readouterr()
        assert "=== Migration Summary ===" in captured.out
        assert "Successful migrations: 1" in captured.out
        assert "Failed migrations: 1" in captured.out
        assert "Failed to migrate the following services:" in captured.err
        assert service_api_route_hub.api_slug in captured.err


@pytest.mark.django_db(transaction=True)
def test_single_service_migration(
    admin_user,
    capsys,
    service_api_route_controller,
    patched_resource_client,
    system_user,
):
    """Test migration with only a single service available"""

    service_api_route_controller.api_slug = "test-controller-slug"
    service_api_route_controller.gateway_path = "/api/test-controller-slug/"
    service_api_route_controller.save()

    with (
        patch('aap_gateway_api.utils.resources_client.GWResourceAPIClient') as mock_client_class,
        patch('aap_gateway_api.utils.jwt_token.create_signed_jwt') as mock_jwt,
        patch('aap_gateway_api.utils.jwt_token.get_jwt_rsa_key') as mock_key,
        patch('aap_gateway_api.management.commands.migrate_service_data.Command._ensure_superuser_consistency') as mock_consistency_check,
        patch('aap_gateway_api.management.commands.migrate_service_data.Command.load_types_and_permissions'),
    ):
        mock_jwt.return_value = 'fake-jwt-token'
        mock_key.return_value = 'fake-key'
        mock_consistency_check.return_value = None

        mock_client = Mock()
        setup_basic_service_client_mocks(mock_client, service_api_route_controller, admin_user)

        mock_client.list_resources.return_value.json.return_value = {
            "count": 0,
            "results": [],
        }
        mock_client_class.return_value = mock_client

        call_command("migrate_service_data", username=admin_user.username)

        captured = capsys.readouterr()
        processing_lines = [line for line in captured.out.splitlines() if "Processing service:" in line]
        assert "Found 1 services to migrate" in captured.out
        assert processing_lines == [f"=== Processing service: {service_api_route_controller.api_slug} (1/1) ==="]
        assert "Successful migrations: 1" in captured.out
        assert "Failed migrations: 0" in captured.out


@pytest.mark.django_db(transaction=True)
def test_no_services_found_error(admin_user):
    """Test error when no DefaultServiceType services are found"""
    with pytest.raises(CommandError) as exc_info:
        call_command("migrate_service_data", username=admin_user.username)

    assert "No services found with expected service types" in str(exc_info.value)


def test_report_migration_summary_raises_on_failures():
    """Test that _report_migration_summary raises CommandError when failed_services is non-empty."""
    cmd = MigrateCommand()
    cmd.stdout = Mock()
    cmd.stderr = Mock()

    with pytest.raises(CommandError) as exc_info:
        cmd._report_migration_summary(service_apis=[], successful_services=[], failed_services={"my-svc": "some error"})

    assert "my-svc" in str(exc_info.value)


def test_report_migration_summary_no_error_on_success():
    """Test that _report_migration_summary does not raise when all services succeed."""
    cmd = MigrateCommand()
    cmd.stdout = Mock()
    cmd.stderr = Mock()

    # Should not raise
    cmd._report_migration_summary(service_apis=[], successful_services=["controller"], failed_services={})

    # Verify the summary was written to stdout
    written_output = " ".join(str(call) for call in cmd.stdout.write.call_args_list)
    assert "Successful migrations: 1" in written_output


def test_pending_rbac_rebuild_blocks_completion():
    """Migration completion is blocked while any RBAC rebuild work remains."""
    cmd = MigrateCommand()
    cmd.stdout = Mock()
    cmd.stderr = Mock()

    with patch("aap_gateway_api.management.commands.migrate_service_data._CursorStore.has_pending_role_ids", return_value=True):
        with pytest.raises(CommandError, match="RBAC cache rebuild is still pending"):
            cmd._ensure_no_pending_rbac_rebuilds()


@pytest.mark.django_db
def test_add_arguments_registers_expected_args():
    """Test that add_arguments registers all expected CLI arguments."""
    cmd = MigrateCommand()
    parser = cmd.create_parser("manage.py", "migrate_service_data")

    expected_flags = ["--api-slug", "--username", "--merge-teams", "--merge-organizations", "--log-file", "--rerun"]
    for flag in expected_flags:
        assert flag in parser._option_string_actions, f"Expected argument {flag} not found in parser"

    # Verify parsing works with known args
    args = parser.parse_args(["--username", "admin"])
    assert args.username == "admin"


def test_warn_ignored_flags_partial():
    """Test that _warn_ignored_flags only warns about the flags that are actually set."""
    cmd = MigrateCommand()
    cmd.stderr = Mock()

    cmd._warn_ignored_flags({"api_slug": "controller"})

    assert cmd.stderr.write.call_count == 1
    warning_text = str(cmd.stderr.write.call_args_list[0])
    assert "--api-slug" in warning_text
    assert "--merge-teams" not in warning_text
    assert "--merge-organizations" not in warning_text
