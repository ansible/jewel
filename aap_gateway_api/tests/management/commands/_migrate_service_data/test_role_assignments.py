"""Tests for RoleAssignmentsMixin: TestPaginateAndCreate, TestMigrateRoleAssignments,
TestBulkResolveAndCreatePage, TestBuildCreationInputs, TestAssignmentResolution,
TestRaiseFetchError, TestGetRoleDefinitionsToExclude,
and integration tests for role assignment migration with live services.

All assignment creation is expected to go through the DAB bulk assignment
pipeline (bulk_give_permissions) — the single writer shared with the
role_user_assignments API path — which persists object_ansible_id and manages
ObjectRoles. Pages write with recompute=False; migrate_role_assignments runs
one RBAC recomputation pass per service after all pages are written.
"""

import uuid
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from ansible_base.rbac.models import RemoteObject, RoleTeamAssignment, RoleUserAssignment
from ansible_base.resource_registry.models import Resource
from django.core.management import call_command
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from aap_gateway_api.management.commands._migrate_service_data.cursor_store import CursorStore
from aap_gateway_api.management.commands._migrate_service_data.role_assignments import (
    AssignmentCandidate,
    AssignmentObjectReference,
    AssignmentPageReferences,
    PermissionGrant,
    ResolvedActorReference,
    ResolvedAssignment,
    _format_pipeline_rejection,
)
from aap_gateway_api.management.commands.migrate_service_data import Command as MigrateCommand
from aap_gateway_api.tests.management.commands._migrate_service_data.conftest import assert_all_resources_synced, kill_test_service, launch_test_service

try:
    from ansible_base.rbac.models import RoleDefinition
except ImportError:
    pass

PIPELINE_PATH = "aap_gateway_api.management.commands._migrate_service_data.role_assignments.bulk_give_permissions"
MODULE_PATH = "aap_gateway_api.management.commands._migrate_service_data.role_assignments"


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("single error", "  single error"),
        (["first error", "second error"], "  first error\n  second error"),
        (
            {"object": ["missing"], "actor": ["invalid"]},
            "  object: [ErrorDetail(string='missing', code='invalid')]\n  actor: [ErrorDetail(string='invalid', code='invalid')]",
        ),
    ],
)
def test_format_pipeline_rejection_uses_one_line_per_validation_detail(detail, expected):
    assert _format_pipeline_rejection(ValidationError(detail)) == expected


def _make_api_response(results, count=None, has_next=False):
    """Build a mock API response with proper status_code and JSON body."""
    if count is None:
        count = len(results)
    resp = Mock()
    resp.status_code = 200
    resp.json.return_value = {
        "count": count,
        "next": "http://fake/next" if has_next else None,
        "results": results,
    }
    return resp


def _user_actor_resource(object_id=42):
    """An actor Resource mock for a user assignment with a valid user content type."""
    return Mock(object_id=object_id, content_type=Mock(app_label="aap_gateway_api", model="user"))


def _remote_content_type(service="awx", app_label="main", model="jobtemplate"):
    """Get or create a remote DABContentType with an explicit id.

    The post-migrate remote-type fixture inserts DABContentType rows with
    explicit ids without advancing the table's serial sequence, so a plain
    ``objects.create()`` draws sequence values that collide with migrated
    rows once enough tests have rolled back. Passing max+1 explicitly (the
    pattern used by the resource API tests) sidesteps the sequence entirely.
    """
    from ansible_base.rbac.models import DABContentType
    from django.db.models import Max

    ct, _ = DABContentType.objects.get_or_create(
        service=service,
        model=model,
        defaults={
            'id': (DABContentType.objects.aggregate(max_id=Max('id'))['max_id'] or 0) + 1,
            'app_label': app_label,
            'api_slug': f'{service}.{model}',
            'pk_field_type': 'integer',
        },
    )
    return ct


def _make_remote_assignment(
    assignment_type,
    actor_ansible_id,
    role_name,
    pk=None,
    content_type=None,
    object_ansible_id=None,
    object_id=None,
):
    """Build a dict matching the service API assignment response format."""
    d = {
        f"{assignment_type}_ansible_id": actor_ansible_id,
        "role_definition": role_name,
        "content_type": content_type or "",
        "object_ansible_id": object_ansible_id,
        "object_id": object_id,
    }
    if pk is not None:
        d["id"] = pk
    return d


def _user_assignment_exists(username, role_definition_name, object_name) -> bool:
    """Helper to check if an assignment exists in gateway post-migration"""
    assignment = RoleUserAssignment.objects.filter(user__username=username, role_definition__name=role_definition_name).first()
    if assignment:
        if object_name is not None:
            return assignment.content_object.name == object_name  # type: ignore
        else:
            return assignment.content_object is None
    else:
        return False


# =============================================================================
# TestPaginateAndCreate
# =============================================================================


@pytest.mark.django_db
class TestPaginateAndCreate:
    def _make_cmd(self):
        cmd = MigrateCommand()
        cmd.client = Mock()
        cmd.stdout = Mock()
        cmd.stderr = Mock()
        cmd._progress_thresholds = {}
        return cmd

    def test_skip_counters_initialized_on_command(self):
        cmd = self._make_cmd()

        assert cmd.skip_counters == {}

    def test_skip_assignment_records_and_warns(self):
        cmd = self._make_cmd()

        cmd._skip_assignment("unresolvable actor", "Warning: actor could not be resolved")

        assert cmd.skip_counters == {"unresolvable actor": 1}
        cmd.stderr.write.assert_called_once_with("Warning: actor could not be resolved")

    def test_first_run_creates_all(self):
        """With cursor at 0, all assignments are fetched and created."""
        resp = _make_api_response(
            [
                _make_remote_assignment("user", "u1", "Org Admin", pk=1),
                _make_remote_assignment("user", "u2", "Org Admin", pk=2),
            ]
        )

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc", "user")
        empty_resp = _make_api_response([])
        list_fn = Mock(side_effect=[resp, empty_resp])

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=2):
            created = cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert created == 2
        new_cursor = CursorStore("test-svc", "user")
        assert new_cursor.last_pk == 2

    def test_cursor_applied_to_filters(self):
        """When cursor has a non-zero last_pk, id__gt is added to filters."""
        resp = _make_api_response([])

        cmd = self._make_cmd()
        seed = CursorStore("test-svc-filter", "user")
        seed.advance(100)
        cursor = CursorStore("test-svc-filter", "user")
        list_fn = Mock(return_value=resp)

        cmd._paginate_and_create(list_fn, "user", [], cursor)

        call_filters = list_fn.call_args[1]["filters"]
        assert call_filters["id__gt"] == "100"

    def test_cursor_zero_in_filters_when_fresh(self):
        """When cursor is fresh (last_pk=0), id__gt=0 is added to filters."""
        resp = _make_api_response([])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-zero", "user")
        list_fn = Mock(return_value=resp)

        cmd._paginate_and_create(list_fn, "user", [], cursor)

        call_filters = list_fn.call_args[1]["filters"]
        assert call_filters["id__gt"] == "0"

    def test_cursor_advances_per_page(self):
        """Cursor is advanced in DB after each page for crash safety."""
        page1 = _make_api_response([_make_remote_assignment("user", "u1", "Role1", pk=10)], has_next=True)
        page2 = _make_api_response([_make_remote_assignment("user", "u2", "Role1", pk=20)])
        empty = _make_api_response([])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-pages", "user")
        list_fn = Mock(side_effect=[page1, page2, empty])

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=1):
            created = cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert created == 2
        assert cursor.last_pk == 0
        new_cursor = CursorStore("test-svc-pages", "user")
        assert new_cursor.last_pk == 20

    def test_empty_result_no_cursor_change(self):
        """When API returns 0 results, cursor stays unchanged."""
        resp = _make_api_response([])

        cmd = self._make_cmd()
        seed = CursorStore("test-svc-empty", "user")
        seed.advance(50)
        cursor = CursorStore("test-svc-empty", "user")
        list_fn = Mock(return_value=resp)

        with patch.object(cmd, "_bulk_resolve_and_create_page") as mock_bulk:
            created = cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert created == 0
        mock_bulk.assert_not_called()
        new_cursor = CursorStore("test-svc-empty", "user")
        assert new_cursor.last_pk == 50

    def test_http_error_raises_immediately_with_body_preview(self):
        """HTTP error raises RuntimeError immediately with response body preview."""
        error_resp = Mock()
        error_resp.status_code = 500
        error_resp.text = "Internal Server Error: database connection lost"

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-err", "user")
        list_fn = Mock(return_value=error_resp)

        with pytest.raises(RuntimeError, match="Failed to fetch user assignments page 1: HTTP 500"):
            cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert list_fn.call_count == 1

    def test_http_error_mid_pagination_saves_cursor(self):
        """HTTP error on page 2: page 1 done, cursor saved at page 1's last PK."""
        page1 = _make_api_response([_make_remote_assignment("user", "u1", "Role1", pk=10)], has_next=True)
        error_resp = Mock()
        error_resp.status_code = 500
        error_resp.text = "Internal Server Error"

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-mid", "user")
        list_fn = Mock(side_effect=[page1, error_resp])

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=1):
            with pytest.raises(RuntimeError, match="Failed to fetch user assignments page 2"):
                cmd._paginate_and_create(list_fn, "user", [], cursor)

        new_cursor = CursorStore("test-svc-mid", "user")
        assert new_cursor.last_pk == 10

    def test_missing_pk_raises_runtime_error(self):
        """If the API returns an assignment without an 'id' field, RuntimeError is raised."""
        resp = _make_api_response([{"user_ansible_id": "u1", "role_definition": "Role1"}])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-nopk", "user")
        list_fn = Mock(return_value=resp)

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=1):
            with pytest.raises(RuntimeError, match="without 'id' field"):
                cmd._paginate_and_create(list_fn, "user", [], cursor)

    def test_role_exclusion_filter_applied(self):
        """Role exclusion filter is passed to the API when non-empty."""
        resp = _make_api_response([])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-excl", "user")
        list_fn = Mock(return_value=resp)

        cmd._paginate_and_create(list_fn, "user", ["Platform Auditor", "Organization Admin"], cursor)

        call_filters = list_fn.call_args[1]["filters"]
        assert "not__role_definition__name__in" in call_filters

    def test_multi_page_snapshot_prevents_skipping(self):
        """Verify that id__gt filter uses the sliding window value correctly."""
        page1 = _make_api_response([_make_remote_assignment("user", "u1", "Role1", pk=10)], has_next=True)
        page2 = _make_api_response([_make_remote_assignment("user", "u2", "Role1", pk=20)])
        empty = _make_api_response([])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-snapshot", "user")

        captured_id_gts = []
        pages = iter([page1, page2, empty])

        def capture_filters(**kwargs):
            captured_id_gts.append(kwargs["filters"]["id__gt"])
            return next(pages)

        list_fn = Mock(side_effect=capture_filters)

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=1):
            cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert captured_id_gts[0] == "0"
        assert captured_id_gts[1] == "10"

        new_cursor = CursorStore("test-svc-snapshot", "user")
        assert new_cursor.last_pk == 20

    def test_deletion_during_pagination_does_not_skip_items(self):
        """Sliding window using id__gt is stable against mid-run deletions."""
        page1 = _make_api_response(
            [
                _make_remote_assignment("user", "u1", "Role1", pk=5),
                _make_remote_assignment("user", "u2", "Role1", pk=10),
            ],
            has_next=True,
        )
        # Between pages, items with lower PKs "disappear" -- doesn't matter
        # because we use id__gt=10 (last PK from page 1)
        page2 = _make_api_response(
            [
                _make_remote_assignment("user", "u3", "Role1", pk=15),
                _make_remote_assignment("user", "u4", "Role1", pk=20),
            ],
            has_next=True,
        )
        page3 = _make_api_response(
            [
                _make_remote_assignment("user", "u5", "Role1", pk=25),
            ],
        )
        empty = _make_api_response([])

        cmd = self._make_cmd()
        cursor = CursorStore("test-svc-deletion", "user")

        captured_id_gts = []
        pages = iter([page1, page2, page3, empty])

        def capture_filters(**kwargs):
            captured_id_gts.append(kwargs["filters"]["id__gt"])
            return next(pages)

        list_fn = Mock(side_effect=capture_filters)

        with patch.object(cmd, "_bulk_resolve_and_create_page", return_value=1):
            created = cmd._paginate_and_create(list_fn, "user", [], cursor)

        assert list_fn.call_count == 4
        assert created == 3  # 1 per page from mock

        # Verify sliding window: page1 id__gt=0, page2 id__gt=10, page3 id__gt=20
        assert captured_id_gts[0] == "0"
        assert captured_id_gts[1] == "10"
        assert captured_id_gts[2] == "20"

        new_cursor = CursorStore("test-svc-deletion", "user")
        assert new_cursor.last_pk == 25


# =============================================================================
# TestMigrateRoleAssignments
# =============================================================================


@pytest.mark.django_db
class TestMigrateRoleAssignments:
    def _make_cmd(self):
        cmd = MigrateCommand()
        cmd.client = Mock()
        cmd.stdout = Mock()
        cmd.stderr = Mock()
        cmd._progress_thresholds = {}
        return cmd

    def test_processes_user_and_team(self):
        """Both user and team assignment types are processed with separate cursors."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", return_value=3) as mock_paginate:
            cmd.migrate_role_assignments("controller", "controller")

        assert mock_paginate.call_count == 2
        call_types = [call[0][1] for call in mock_paginate.call_args_list]
        assert call_types == ["user", "team"]

    def test_creates_cursors_per_service(self):
        """Each service gets its own cursor records in the DB."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", return_value=0):
            cmd.migrate_role_assignments("controller", "controller")

        user_cursor = CursorStore("controller", "user")
        team_cursor = CursorStore("controller", "team")
        assert user_cursor.last_pk == 0
        assert team_cursor.last_pk == 0

    def test_http_failure_propagates(self):
        """RuntimeError from _paginate_and_create propagates to fail the service."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", side_effect=RuntimeError("HTTP 500")):
            with pytest.raises(RuntimeError, match="HTTP 500"):
                cmd.migrate_role_assignments("controller", "controller")

    def test_no_drift_completes_normally(self):
        """When migration completes successfully, completion message is logged."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", return_value=5):
            cmd.migrate_role_assignments("controller", "controller")

        cmd.stdout.write.assert_any_call("Role assignment migration for controller completed (10 total created)")

    def test_per_assignment_type_counts_logged(self):
        """Created counts are logged per assignment type."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", return_value=2):
            cmd.migrate_role_assignments("controller", "controller")

        cmd.stdout.write.assert_any_call("  user: 2 assignments created")
        cmd.stdout.write.assert_any_call("  team: 2 assignments created")

    def test_skip_summary_logged(self):
        """Skip reasons accumulate into an end-of-migration summary."""
        cmd = self._make_cmd()

        def fake_paginate(list_fn, assignment_type, roles_to_exclude, cursor):
            cmd.skip_counters.update({"unknown role definition": 1, "unresolvable actor": 2})
            return 1

        with patch.object(cmd, "_paginate_and_create", side_effect=fake_paginate):
            cmd.migrate_role_assignments("controller", "controller")

        # user and team each record 3 skips through fake_paginate
        summary = [c[0][0] for c in cmd.stderr.write.call_args_list if "assignments skipped" in c[0][0]]
        assert len(summary) == 1
        assert "6 assignments skipped" in summary[0]
        assert "\n  - unknown role definition: 2" in summary[0]
        assert "\n  - unresolvable actor: 4" in summary[0]

    def test_no_skip_summary_when_nothing_skipped(self):
        """A fully-clean migration logs no skip summary."""
        cmd = self._make_cmd()

        with patch.object(cmd, "_paginate_and_create", return_value=1):
            cmd.migrate_role_assignments("controller", "controller")

        for c in cmd.stderr.write.call_args_list:
            assert "skipped" not in c[0][0]

    def test_single_final_rbac_rebuild_per_service(self):
        """The RBAC cache is rebuilt once per service, not once per page.

        Pages write with recompute=False and the touched object roles
        accumulate; migrate_role_assignments then runs one
        compute_team_member_roles + recompute_role_evaluations pass covering
        both assignment types.
        """
        cmd = self._make_cmd()

        def fake_paginate(list_fn, assignment_type, roles_to_exclude, cursor):
            cmd._object_roles_to_recompute.update({101, 102} if assignment_type == "user" else {103})
            return 2

        with (
            patch.object(cmd, "_paginate_and_create", side_effect=fake_paginate),
            patch(f"{MODULE_PATH}.compute_team_member_roles") as mock_team_roles,
            patch(f"{MODULE_PATH}.recompute_role_evaluations") as mock_recompute,
            patch(f"{MODULE_PATH}.ObjectRole") as mock_object_role,
        ):
            cmd.migrate_role_assignments("controller", "controller")

        mock_team_roles.assert_called_once()
        mock_recompute.assert_called_once()
        assert mock_object_role.objects.filter.call_args[1]["pk__in"] == {101, 102, 103}
        rebuild_logs = [c[0][0] for c in cmd.stdout.write.call_args_list + cmd.stderr.write.call_args_list if "Rebuilding RBAC cache" in c[0][0]]
        assert len(rebuild_logs) == 1

    def test_final_rbac_rebuild_runs_even_when_migration_fails(self):
        """A failed page still gets a consistent cache for what was written.

        The rebuild runs in a finally block, so an HTTP failure mid-migration
        leaves correct evaluation data for the pages already imported.
        """
        cmd = self._make_cmd()

        def failing_paginate(list_fn, assignment_type, roles_to_exclude, cursor):
            if assignment_type == "user":
                cmd._object_roles_to_recompute.update({101})
                return 1
            raise RuntimeError("HTTP 500")

        with (
            patch.object(cmd, "_paginate_and_create", side_effect=failing_paginate),
            patch(f"{MODULE_PATH}.compute_team_member_roles") as mock_team_roles,
            patch(f"{MODULE_PATH}.recompute_role_evaluations") as mock_recompute,
        ):
            with pytest.raises(RuntimeError, match="HTTP 500"):
                cmd.migrate_role_assignments("controller", "controller")

        mock_team_roles.assert_called_once()
        mock_recompute.assert_called_once()

    def test_pending_roles_reload_and_clear_on_successful_rerun(self):
        """Reruns rebuild roles left pending after a previous failed rebuild."""
        cmd = self._make_cmd()
        service_slug = "retry-rbac-rebuild"
        CursorStore.clear_pending_role_ids(service_slug)
        CursorStore.record_pending_role_ids(service_slug, {101})

        with (
            patch.object(cmd, "_paginate_and_create", return_value=0),
            patch(f"{MODULE_PATH}.compute_team_member_roles"),
            patch(f"{MODULE_PATH}.recompute_role_evaluations") as mock_recompute,
        ):
            cmd.migrate_role_assignments(service_slug, "controller")

        mock_recompute.assert_called_once()
        assert cmd._object_roles_to_recompute == {101}
        assert CursorStore.load_pending_role_ids(service_slug) == set()

    def test_no_rbac_rebuild_without_assignments(self):
        """A service with nothing to write skips the rebuild entirely."""
        cmd = self._make_cmd()

        with (
            patch.object(cmd, "_paginate_and_create", return_value=0),
            patch(f"{MODULE_PATH}.compute_team_member_roles") as mock_team_roles,
        ):
            cmd.migrate_role_assignments("controller", "controller")

        mock_team_roles.assert_not_called()

    def test_failed_rbac_rebuild_retains_pending_roles_and_raises(self):
        """A failed rebuild keeps retryable work and fails the service."""
        cmd = self._make_cmd()
        service_slug = "failed-rbac-rebuild"
        cmd._object_roles_to_recompute = {101}

        with (
            patch(f"{MODULE_PATH}.compute_team_member_roles"),
            patch(f"{MODULE_PATH}.recompute_role_evaluations", side_effect=Exception("boom")),
        ):
            with pytest.raises(RuntimeError, match=f"RBAC cache rebuild failed for {service_slug}"):
                cmd._recompute_rbac_state(service_slug, 3)

        errors = [c[0][0] for c in cmd.stderr.write.call_args_list if "RBAC cache rebuild failed" in c[0][0]]
        assert errors
        assert "role evaluations may remain stale until a subsequent RBAC recomputation succeeds" in errors[0]
        assert CursorStore.load_pending_role_ids(service_slug) == {101}

    def test_cursor_store_receives_log_fn(self):
        """CursorStore is instantiated with log_fn=cmd._log."""
        cmd = self._make_cmd()

        with (
            patch.object(cmd, "_paginate_and_create", return_value=0),
            patch("aap_gateway_api.management.commands._migrate_service_data.role_assignments.CursorStore") as mock_cursor_cls,
        ):
            mock_cursor_cls.return_value = Mock(last_pk=0)
            cmd.migrate_role_assignments("controller", "controller")

        for call_obj in mock_cursor_cls.call_args_list:
            assert call_obj[1]["log_fn"] == cmd._log


# =============================================================================
# TestBulkResolveAndCreatePage
# ==============================================================================


@pytest.mark.django_db
class TestBulkResolveAndCreatePage:
    def _make_cmd(self):
        cmd = MigrateCommand()
        cmd.client = Mock()
        cmd.stdout = Mock()
        cmd.stderr = Mock()
        cmd._progress_thresholds = {}
        return cmd

    def test_empty_results_returns_zero(self):
        """Empty results list creates nothing."""
        cmd = self._make_cmd()
        created = cmd._bulk_resolve_and_create_page([], "user")
        assert created == 0

    def test_missing_actor_id_skipped(self):
        """Assignment with user_ansible_id=None is skipped."""
        cmd = self._make_cmd()
        results = [_make_remote_assignment("user", None, "SomeRole", pk=1)]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0

    def test_missing_role_name_skipped(self):
        """Assignment with role_definition=None is skipped."""
        cmd = self._make_cmd()
        results = [_make_remote_assignment("user", str(uuid.uuid4()), None, pk=1)]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0

    def test_unknown_role_definition_warns(self):
        """Non-existent role definition produces a warning."""
        cmd = self._make_cmd()
        results = [_make_remote_assignment("user", str(uuid.uuid4()), "NonexistentRoleXYZ", pk=1)]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        msg = cmd.stderr.write.call_args[0][0]
        assert "Unable to find role definition 'NonexistentRoleXYZ'" in msg

    def test_missing_actor_resource_warns(self):
        """Valid role but fake actor UUID produces a warning."""
        cmd = self._make_cmd()
        RoleDefinition.objects.get_or_create(name="Test Bulk Actor Role", defaults={"managed": False})
        fake_actor_id = str(uuid.uuid4())
        results = [_make_remote_assignment("user", fake_actor_id, "Test Bulk Actor Role", pk=1)]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        msg = cmd.stderr.write.call_args[0][0]
        assert f"Unable to find user with ansible_id {fake_actor_id}" in msg

    def test_missing_actor_instance_warns(self):
        """A resource row whose local actor instance is missing skips the item."""
        from aap_gateway_api.models import User

        cmd = self._make_cmd()
        RoleDefinition.objects.get_or_create(name="Test Bulk Actor Instance Role", defaults={"managed": False})

        user = User.objects.create(username="bulk-actor-gone-user")
        resource = Resource.objects.get(ansible_id=user.resource.ansible_id)
        resource.object_id = "999999"  # point the resource at a pk with no local user
        resource.save(update_fields=["object_id"])

        results = [_make_remote_assignment("user", str(user.resource.ansible_id), "Test Bulk Actor Instance Role", pk=1)]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        msg = cmd.stderr.write.call_args[0][0]
        assert f"Unable to resolve user with ansible_id {user.resource.ansible_id}" in msg

    def test_missing_object_resource_warns(self):
        """Valid actor but fake object UUID produces a warning."""
        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-obj-missing-user")
        rd, _ = RoleDefinition.objects.get_or_create(name="Test Bulk Obj Role", defaults={"managed": False})
        fake_obj_id = str(uuid.uuid4())
        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Obj Role",
                pk=1,
                object_ansible_id=fake_obj_id,
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        msg = cmd.stderr.write.call_args[0][0]
        assert "unexpectedly carries object_ansible_id" in msg

    def test_global_assignment_created(self):
        """Global assignment (no object_ansible_id/object_id) creates successfully
        and is idempotent — calling twice does not duplicate."""
        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-global-user")
        RoleDefinition.objects.get_or_create(name="Test Bulk Global Role", defaults={"managed": False})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Global Role",
                pk=1,
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 1

        # Second call should be idempotent — no new rows created
        created2 = cmd._bulk_resolve_and_create_page(results, "user")
        assert created2 == 0
        assert RoleUserAssignment.objects.filter(user=user, role_definition__name="Test Bulk Global Role", object_role__isnull=True).count() == 1

    def test_object_assignment_created(self):
        """Object-scoped assignment creates successfully with its object_ansible_id
        persisted by the pipeline, matching the role_user_assignments API path."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-obj-user")
        org = Organization.objects.create(name="bulk-obj-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(
            name="Test Bulk Obj Assign Role",
            defaults={"managed": False, "content_type": ct},
        )

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Obj Assign Role",
                pk=1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 1

        assignment = RoleUserAssignment.objects.get(user=user, role_definition__name="Test Bulk Obj Assign Role")
        assert assignment.content_object == org
        # The pipeline must resolve and persist the object's ansible_id so that
        # consuming services' resource_sync matches this assignment by UUID
        # instead of falling back to the raw gateway integer pk
        assert str(assignment.object_ansible_id) == str(org.resource.ansible_id)

    def test_object_assignment_persists_ansible_id_via_pipeline(self):
        """The page's content-object triples carry real instances so the pipeline
        can resolve their ansible_ids from the resource registry."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-obj-pipeline-user")
        org = Organization.objects.create(name="bulk-obj-pipeline-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Bulk Obj Pipeline Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Obj Pipeline Role",
                pk=1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            )
        ]

        with patch(PIPELINE_PATH, side_effect=lambda **kwargs: [Mock(pk=10**9, created=timezone.now())]) as mock_pipeline:
            created = cmd._bulk_resolve_and_create_page(results, "user")

        assert created == 1
        assert mock_pipeline.call_count == 1
        triples = mock_pipeline.call_args[1]["user_permissions"]
        assert len(triples) == 1
        rd_passed, actor_passed, content_object_passed = triples[0]
        assert rd_passed.name == "Test Bulk Obj Pipeline Role"
        assert actor_passed == user
        assert content_object_passed == org

    def test_object_assignment_without_ansible_id_not_created(self):
        """An item referencing a shared (gateway-hosted) object only by a raw
        remote integer must not be imported as a corrupt integer-keyed row."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-obj-noansible-user")
        org = Organization.objects.create(name="bulk-obj-noansible-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Bulk Obj NoAnsible Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Obj NoAnsible Role",
                pk=1,
                content_type="shared.organization",
                object_id="777",
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        assert not RoleUserAssignment.objects.filter(user=user).exists()
        msg = cmd.stderr.write.call_args[0][0]
        assert "has no object_ansible_id" in msg

    def test_remote_object_assignment_via_raw_object_id(self):
        """Remote content types are keyed by the remote service's own pk: an
        integer object_id still imports, as a RemoteObject-backed assignment
        with object_ansible_id unset (legacy behavior, now via the pipeline)."""
        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-remote-user")
        ct = _remote_content_type()
        RoleDefinition.objects.get_or_create(name="Test Bulk Remote Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Remote Role",
                pk=1,
                content_type="main.jobtemplate",
                object_id="4711",
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 1

        assignment = RoleUserAssignment.objects.get(user=user, role_definition__name="Test Bulk Remote Role")
        assert assignment.content_type_id == ct.id
        assert assignment.object_id == "4711"
        # Remote objects are not resolvable against the gateway's registry, so
        # they stay keyed by raw pk — the same convention role consumers use.
        assert assignment.object_ansible_id is None

    def test_remote_object_assignment_persists_payload_uuid(self):
        """Remote assignments that arrive with a UUID persist it instead of landing NULL.

        The DAB writer derives object UUIDs from the local Resource table,
        which only covers gateway-hosted content types, so the payload UUID is
        applied to the persisted row explicitly after the bulk write. No local
        Resource row exists for the remote object — the payload UUID is
        authoritative from the source service and trusted verbatim.
        """
        import uuid as uuidlib

        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-remote-uuid-user")
        ct = _remote_content_type()
        RoleDefinition.objects.get_or_create(name="Test Bulk Remote UUID Role", defaults={"managed": False, "content_type": ct})

        obj_ansible_id = str(uuidlib.uuid4())

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Remote UUID Role",
                pk=1,
                content_type="main.jobtemplate",
                object_ansible_id=obj_ansible_id,
                object_id="4711",
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 1

        assignment = RoleUserAssignment.objects.get(user=user, role_definition__name="Test Bulk Remote UUID Role")
        assert assignment.content_type_id == ct.id
        assert assignment.object_id == "4711"
        assert str(assignment.object_ansible_id) == obj_ansible_id

        # Idempotent re-run must not duplicate the row or lose the UUID.
        created2 = cmd._bulk_resolve_and_create_page(results, "user")
        assert created2 == 0
        assignment.refresh_from_db()
        assert str(assignment.object_ansible_id) == obj_ansible_id

    def test_remote_assignment_rerun_repairs_existing_null_uuid(self):
        """A rerun repairs a previously imported remote assignment left NULL."""
        import uuid as uuidlib

        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-remote-repair-user")
        content_type = _remote_content_type()
        role, _ = RoleDefinition.objects.get_or_create(name="Test Bulk Remote Repair Role", defaults={"managed": False, "content_type": content_type})
        object_ansible_id = str(uuidlib.uuid4())
        cmd = self._make_cmd()
        initial_results = [_make_remote_assignment("user", str(user.resource.ansible_id), role.name, pk=1, object_id="4712")]
        assert cmd._bulk_resolve_and_create_page(initial_results, "user") == 1
        assignment = RoleUserAssignment.objects.get(user=user, role_definition=role)
        assert assignment.object_ansible_id is None

        created = cmd._bulk_resolve_and_create_page(
            [_make_remote_assignment("user", str(user.resource.ansible_id), role.name, pk=1, object_ansible_id=object_ansible_id, object_id="4712")],
            "user",
        )

        assert created == 0
        assignment.refresh_from_db()
        assert str(assignment.object_ansible_id) == object_ansible_id

    def test_conflicting_payload_uuids_for_target_are_skipped(self):
        """A source page cannot choose an arbitrary UUID for one remote target."""
        import uuid as uuidlib

        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-conflicting-uuid-user")
        content_type = _remote_content_type()
        role, _ = RoleDefinition.objects.get_or_create(name="Test Bulk Conflicting UUID Role", defaults={"managed": False, "content_type": content_type})
        cmd = self._make_cmd()
        results = [
            _make_remote_assignment("user", str(user.resource.ansible_id), role.name, pk=1, object_ansible_id=str(uuidlib.uuid4()), object_id="4713"),
            _make_remote_assignment("user", str(user.resource.ansible_id), role.name, pk=2, object_ansible_id=str(uuidlib.uuid4()), object_id="4713"),
        ]

        assert cmd._bulk_resolve_and_create_page(results, "user") == 0
        assert cmd.skip_counters["conflicting object_ansible_id"] == 2
        assert not RoleUserAssignment.objects.filter(user=user, role_definition=role).exists()

    def test_team_assignment_persists_gateway_object_uuid(self):
        """Team assignments receive the same object UUID guarantee as user assignments."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, Team

        organization = Organization.objects.create(name="bulk-team-target-organization")
        team = Team.objects.create(name="bulk-team-actor", organization=organization)
        content_type = DABContentType.objects.get_for_model(Organization)
        role, _ = RoleDefinition.objects.get_or_create(name="Test Bulk Team UUID Role", defaults={"managed": False, "content_type": content_type})

        created = self._make_cmd()._bulk_resolve_and_create_page(
            [
                _make_remote_assignment(
                    "team",
                    str(team.resource.ansible_id),
                    role.name,
                    pk=1,
                    object_ansible_id=str(organization.resource.ansible_id),
                )
            ],
            "team",
        )

        assert created == 1
        assignment = RoleTeamAssignment.objects.get(team=team, role_definition=role)
        assert assignment.object_ansible_id == organization.resource.ansible_id

    def test_remote_object_assignment_without_object_id_skipped(self):
        """A remote item with a UUID but no object_id cannot key the assignment
        row (the DAB writer and RemoteObject stand-in need a pk), so it is
        skipped with a counter instead of crashing the page."""
        import uuid as uuidlib

        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-remote-nopk-user")
        ct = _remote_content_type()
        RoleDefinition.objects.get_or_create(name="Test Bulk Remote NoPk Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Remote NoPk Role",
                pk=1,
                content_type="main.jobtemplate",
                object_ansible_id=str(uuidlib.uuid4()),
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        assert cmd.skip_counters == {"remote object without object_id": 1}
        assert not RoleUserAssignment.objects.filter(user=user, role_definition__name="Test Bulk Remote NoPk Role").exists()

    def test_remote_object_assignment_with_malformed_uuid_skipped(self):
        """A malformed payload UUID on a remote item is skipped with a counter
        rather than reaching the UUIDField bulk update and crashing the page."""
        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-remote-baduuid-user")
        ct = _remote_content_type()
        RoleDefinition.objects.get_or_create(name="Test Bulk Remote Bad UUID Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Remote Bad UUID Role",
                pk=1,
                content_type="main.jobtemplate",
                object_ansible_id="not-a-uuid",
                object_id="4711",
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 0
        assert cmd.skip_counters == {"invalid object_ansible_id": 1}
        assert not RoleUserAssignment.objects.filter(user=user, role_definition__name="Test Bulk Remote Bad UUID Role").exists()

    def test_mixed_page_gateway_and_remote_uuid_targets(self):
        """One page mixing gateway-hosted and remote targets resolves both
        correctly: the org UUID against the gateway Resource table (collision
        protection) and the remote UUID verbatim from the payload.

        Mirrors the customer scenario where credential grants arrive in the
        same import page as organization grants.
        """
        import uuid as uuidlib

        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-mixed-remote-user")
        org = Organization.objects.create(name="bulk-mixed-remote-org")
        org_ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Mixed Org Role", defaults={"managed": False, "content_type": org_ct})
        remote_ct = _remote_content_type(model="credential")
        RoleDefinition.objects.get_or_create(name="Test Mixed Credential Role", defaults={"managed": False, "content_type": remote_ct})

        remote_uuid = str(uuidlib.uuid4())
        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Mixed Org Role",
                pk=1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            ),
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Mixed Credential Role",
                pk=2,
                content_type="main.credential",
                object_ansible_id=remote_uuid,
                object_id="4711",
            ),
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 2

        org_assignment = RoleUserAssignment.objects.get(user=user, role_definition__name="Test Mixed Org Role")
        assert org_assignment.content_object == org
        assert str(org_assignment.object_ansible_id) == str(org.resource.ansible_id)
        remote_assignment = RoleUserAssignment.objects.get(user=user, role_definition__name="Test Mixed Credential Role")
        assert remote_assignment.content_type_id == remote_ct.id
        assert remote_assignment.object_id == "4711"
        assert str(remote_assignment.object_ansible_id) == remote_uuid

    def test_skip_reasons_accumulate_as_counters(self):
        """Each skipped item also bumps a per-reason counter for the summary."""
        from aap_gateway_api.models import User

        user = User.objects.create(username="bulk-skip-count-user")
        RoleDefinition.objects.get_or_create(name="Test Bulk Skip Role", defaults={"managed": False})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment("user", str(user.resource.ansible_id), "NoSuchRole", pk=1),
            _make_remote_assignment("user", "00000000-0000-0000-0000-000000000000", "Test Bulk Skip Role", pk=2),
            _make_remote_assignment("user", str(user.resource.ansible_id), "Test Bulk Skip Role", pk=3),
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 1
        assert cmd.skip_counters == {"unknown role definition": 1, "unresolvable actor": 1}

    def test_team_assignment_type(self):
        """Team assignment type uses RoleTeamAssignment model."""
        from aap_gateway_api.models import Organization, Team

        org = Organization.objects.create(name="bulk-team-org")
        team = Team.objects.create(name="bulk-team-actor", organization=org)
        RoleDefinition.objects.get_or_create(name="Test Bulk Team Role", defaults={"managed": False})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "team",
                str(team.resource.ansible_id),
                "Test Bulk Team Role",
                pk=1,
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "team")
        assert created == 1
        assert RoleTeamAssignment.objects.filter(team=team, role_definition__name="Test Bulk Team Role").exists()

    def test_user_assignment_with_team_actor_uuid_skipped(self):
        """A team UUID on a user assignment cannot resolve a colliding user.

        The actor resource's integer object_id is looked up against the user
        table, so without type validation a team whose pk collides with a
        user's pk would grant the role to the wrong user.
        """
        from aap_gateway_api.models import Organization, Team, User

        org = Organization.objects.create(name="actor-mismatch-user-org")
        user = User.objects.create(username="actor-mismatch-user", pk=101)
        team = Team.objects.create(name="actor-mismatch-team", organization=org, pk=101)
        assert user.pk == team.pk
        RoleDefinition.objects.get_or_create(name="Test Actor Mismatch Role", defaults={"managed": False})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(team.resource.ansible_id),
                "Test Actor Mismatch Role",
                pk=1,
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")

        assert created == 0
        assert cmd.skip_counters["actor type mismatch"] == 1
        assert not RoleUserAssignment.objects.filter(user=user).exists()

    def test_team_assignment_with_user_actor_uuid_skipped(self):
        """A user UUID on a team assignment cannot resolve a colliding team.

        Mirror of the user-side test: the user resource's object_id is looked
        up against the team table, so a colliding team pk would grant the
        role to the wrong team.
        """
        from aap_gateway_api.models import Organization, Team, User

        org = Organization.objects.create(name="actor-mismatch-team-org")
        user = User.objects.create(username="actor-mismatch-user-2", pk=102)
        team = Team.objects.create(name="actor-mismatch-team-2", organization=org, pk=102)
        assert user.pk == team.pk
        RoleDefinition.objects.get_or_create(name="Test Actor Mismatch Team Role", defaults={"managed": False})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "team",
                str(user.resource.ansible_id),
                "Test Actor Mismatch Team Role",
                pk=1,
            )
        ]
        created = cmd._bulk_resolve_and_create_page(results, "team")

        assert created == 0
        assert cmd.skip_counters["actor type mismatch"] == 1
        assert not RoleTeamAssignment.objects.filter(team=team).exists()

    def test_mixed_global_and_object(self):
        """Mix of global and object-scoped assignments returns correct totals."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-mixed-user")
        org = Organization.objects.create(name="bulk-mixed-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Bulk Mixed Global", defaults={"managed": False})
        RoleDefinition.objects.get_or_create(
            name="Test Bulk Mixed Obj",
            defaults={"managed": False, "content_type": ct},
        )

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Mixed Global",
                pk=1,
            ),
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Mixed Obj",
                pk=2,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            ),
        ]
        created = cmd._bulk_resolve_and_create_page(results, "user")
        assert created == 2

    def test_idempotent_via_pipeline_conflicts(self):
        """Calling twice with the same data does not duplicate rows — the
        pipeline's ON CONFLICT DO NOTHING skips existing rows."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-idempotent-user")
        org = Organization.objects.create(name="bulk-idempotent-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Bulk Idempotent Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Bulk Idempotent Role",
                pk=1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            )
        ]
        created1 = cmd._bulk_resolve_and_create_page(results, "user")
        assert created1 == 1

        created2 = cmd._bulk_resolve_and_create_page(results, "user")
        assert created2 == 0
        assert RoleUserAssignment.objects.filter(user__username="bulk-idempotent-user").count() == 1

    def test_pipeline_rejection_isolates_bad_record_by_splitting(self):
        """A batch-level pipeline rejection is binary-split until only the bad
        record falls out; valid halves stay bulk writes and the rejected item
        is logged and skipped like other unresolvable items."""
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-fallback-user")
        org = Organization.objects.create(name="bulk-fallback-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Fallback Role A", defaults={"managed": False, "content_type": ct})
        RoleDefinition.objects.get_or_create(name="Test Fallback Role B", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Fallback Role A",
                pk=1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            ),
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Fallback Role B",
                pk=2,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            ),
        ]

        def fake_bulk(**kwargs):
            perms = kwargs["user_permissions"]
            if any(p[0].name == "Test Fallback Role A" for p in perms):
                raise ValidationError("batch rejected")
            return [Mock(pk=10**9, created=timezone.now()) for _ in perms]

        with patch(PIPELINE_PATH, side_effect=fake_bulk) as mock_pipeline:
            created = cmd._bulk_resolve_and_create_page(results, "user")

        # one rejected batch, then each half retried separately
        assert mock_pipeline.call_count == 3
        assert created == 1
        messages = [call_obj.args[0] for call_obj in cmd.stdout.write.call_args_list + cmd.stderr.write.call_args_list]
        assert any("rejected a batch of 2" in m for m in messages)
        assert any("Test Fallback Role A" in m and "rejected" in m for m in messages)
        assert cmd.skip_counters["rejected by RBAC pipeline"] == 1

    def test_larger_rejected_batch_keeps_valid_items_bulk(self):
        """Splitting a larger batch keeps the valid majority in bulk writes.

        One bad record in a batch of 8 costs O(log n) extra writer calls, not
        one call per record: 1 (rejected batch) + 2 per split level until the
        bad record is a singleton.
        """
        from ansible_base.rbac.models import DABContentType

        from aap_gateway_api.models import Organization, User

        user = User.objects.create(username="bulk-split-user")
        org = Organization.objects.create(name="bulk-split-org")
        ct = DABContentType.objects.get_for_model(org)
        RoleDefinition.objects.get_or_create(name="Test Split Bad Role", defaults={"managed": False, "content_type": ct})
        RoleDefinition.objects.get_or_create(name="Test Split Good Role", defaults={"managed": False, "content_type": ct})

        cmd = self._make_cmd()
        results = [
            _make_remote_assignment(
                "user",
                str(user.resource.ansible_id),
                "Test Split Bad Role" if i == 4 else "Test Split Good Role",
                pk=i,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            )
            for i in range(8)
        ]

        def fake_bulk(**kwargs):
            perms = kwargs["user_permissions"]
            if any(p[0].name == "Test Split Bad Role" for p in perms):
                raise ValidationError("batch rejected")
            return [Mock(pk=10**9, created=timezone.now()) for _ in perms]

        with patch(PIPELINE_PATH, side_effect=fake_bulk) as mock_pipeline:
            created = cmd._bulk_resolve_and_create_page(results, "user")

        assert created == 7
        # batch of 8 -> halves of 4+4 -> bad half splits 2+2 -> 1+1: at most
        # 2*ceil(log2(8)) + 1 writer calls instead of 8 individual ones
        assert mock_pipeline.call_count <= 2 * 3 + 1
        assert cmd.skip_counters["rejected by RBAC pipeline"] == 1

    def test_rejection_splitting_handles_multiple_bad_records_in_odd_batch(self):
        """Odd batches isolate each rejected grant without sacrificing valid grants."""
        cmd = self._make_cmd()
        grants = [PermissionGrant(SimpleNamespace(name=f"role-{index}"), Mock(), Mock()) for index in range(5)]

        def fake_bulk(**kwargs):
            permissions = kwargs["user_permissions"]
            if any(permission[0].name in {"role-1", "role-4"} for permission in permissions):
                raise ValidationError("bad grant")
            return [Mock(pk=index) for index in range(len(permissions))]

        with patch(PIPELINE_PATH, side_effect=fake_bulk):
            created = cmd._grant_permissions_with_rejection_splitting(grants, "user_permissions", "user")

        assert len(created) == 3
        assert cmd.skip_counters["rejected by RBAC pipeline"] == 2

    def test_rejection_splitting_persists_roles_from_successful_split(self):
        """Successful split writes remain retryable when a later split fails."""
        cmd = self._make_cmd()
        cmd.skip_counters = Counter()
        cmd._pending_role_rebuild_service_slug = "split-retry"
        grants = [
            PermissionGrant(SimpleNamespace(name="role-0"), Mock(), Mock()),
            PermissionGrant(SimpleNamespace(name="role-1"), Mock(), Mock()),
        ]

        def fake_bulk(**kwargs):
            permissions = kwargs["user_permissions"]
            if len(permissions) == 2:
                raise ValidationError("split the batch")
            if permissions[0][0].name == "role-0":
                kwargs["affected_role_ids"].update({11})
                return [Mock(pk=1, object_role_id=11, created=timezone.now())]
            raise RuntimeError("database write failed")

        with patch(PIPELINE_PATH, side_effect=fake_bulk):
            with pytest.raises(RuntimeError, match="database write failed"):
                cmd._grant_permissions_with_rejection_splitting(grants, "user_permissions", "user")

        assert cmd._object_roles_to_recompute == {11}
        assert CursorStore.load_pending_role_ids("split-retry") == {11}

    def test_pipeline_write_defers_recomputation(self):
        """Pages write with recompute=False and accumulate object roles for
        the single final recomputation pass."""
        cmd = self._make_cmd()
        row = Mock(pk=1, object_role_id=55)
        candidate = AssignmentCandidate(Mock(content_type=Mock()), Mock(), "42", None, "u1", "actor", "obj")

        def fake_bulk(**kwargs):
            kwargs["affected_role_ids"].update({row.object_role_id})
            return [Mock(pk=row.pk, object_role_id=row.object_role_id, created=timezone.now())]

        with patch(PIPELINE_PATH, side_effect=fake_bulk) as mock_pipeline:
            created = cmd._bulk_create_object_assignments_via_dab([candidate], "user")

        assert created == 1
        assert mock_pipeline.call_args[1]["recompute"] is False
        assert cmd._object_roles_to_recompute == {55}


# =============================================================================
# TestAssignmentCandidatesAndWriters
# =============================================================================


class TestAssignmentCandidatesAndWriters:
    """Each writer defends its own global or object-assignment contract."""

    def _make_cmd(self):
        cmd = MigrateCommand()
        cmd.stdout = Mock()
        cmd.stderr = Mock()
        return cmd

    def test_permission_grant_formats_dab_pipeline_tuple(self):
        role_definition = Mock()
        actor = Mock()
        content_object = Mock()

        permission_grant = PermissionGrant(role_definition, actor, content_object)

        assert permission_grant.as_pipeline_tuple() == (role_definition, actor, content_object)

    def test_global_writer_skips_global_role_with_target(self):
        cmd = self._make_cmd()
        actor = Mock()
        rd = Mock(content_type=None, name="Global Role")
        candidate = AssignmentCandidate(rd, None, "42", None, "u1", actor, None)

        created = cmd._create_global_assignments([candidate], "user")

        assert created == 0
        assert cmd.skip_counters["global role with target"] == 1

    def test_global_writer_uses_role_definition_helper(self):
        cmd = self._make_cmd()
        actor = Mock()
        rd = Mock(content_type=None, name="Global Role")
        candidate = AssignmentCandidate(rd, None, None, None, "u1", actor, None)

        rd.give_global_permission.side_effect = lambda actor: Mock(created=timezone.now())
        with patch(PIPELINE_PATH) as mock_pipeline:
            created = cmd._create_global_assignments([candidate], "user")

        assert created == 1
        rd.give_global_permission.assert_called_once_with(actor)
        mock_pipeline.assert_not_called()

    @pytest.mark.parametrize("missing_content_type", [False, True], ids=["missing-object-id", "missing-content-type"])
    def test_object_writer_skips_object_role_without_target(self, missing_content_type):
        cmd = self._make_cmd()
        actor = Mock()
        ct = Mock(is_remote=False, pk=7, app_label="aap_gateway_api", model="organization")
        rd = Mock(content_type=ct, name="Obj Role")
        candidate = (
            AssignmentCandidate(rd, None, "42", None, "u1", actor, None) if missing_content_type else AssignmentCandidate(rd, ct, None, None, "u1", actor, None)
        )

        created = cmd._bulk_create_object_assignments_via_dab([candidate], "user")

        assert created == 0
        assert cmd.skip_counters["object role without target"] == 1

    def test_candidate_retains_global_role_without_target(self):
        cmd = self._make_cmd()
        actor = Mock()
        rd = Mock(content_type=None, name="Global Role")
        resolved = [ResolvedAssignment(rd, "u1", None, None)]

        candidates = cmd._build_creation_candidates(resolved, {"u1": actor}, {}, "user")

        assert candidates == [AssignmentCandidate(rd, None, None, None, "u1", actor, None)]

    def test_candidate_builder_skips_unresolvable_actor(self):
        cmd = self._make_cmd()
        rd = Mock(content_type=None, name="Global Role")
        resolved = [ResolvedAssignment(rd, "u1", None, None)]

        candidates = cmd._build_creation_candidates(resolved, {}, {}, "user")

        assert candidates == []
        assert cmd.skip_counters == {"unresolvable actor": 1}

    def test_candidate_retains_object_role_with_target(self):
        cmd = self._make_cmd()
        actor = Mock()
        obj = Mock()
        ct = Mock(is_remote=False, pk=7, app_label="aap_gateway_api", model="organization")
        rd = Mock(content_type=ct, name="Obj Role")
        resolved = [ResolvedAssignment(rd, "u1", "42", None)]

        candidates = cmd._build_creation_candidates(resolved, {"u1": actor}, {AssignmentObjectReference(7, "42"): obj}, "user")

        assert candidates == [AssignmentCandidate(rd, ct, "42", None, "u1", actor, obj)]

    def test_remote_object_uses_stand_in(self):
        cmd = self._make_cmd()
        actor = Mock()
        standin_cls = Mock()
        ct = Mock(is_remote=True, pk=9, app_label="main", model="jobtemplate")
        ct.model_class.return_value = standin_cls
        rd = Mock(content_type=ct, name="Remote Role")
        resolved = [ResolvedAssignment(rd, "u1", "4711", None)]

        candidates = cmd._build_creation_candidates(resolved, {"u1": actor}, {}, "user")

        assert len(candidates) == 1
        assert candidates[0].role_definition == rd
        assert candidates[0].actor == actor
        standin_cls.assert_called_once_with(content_type=ct, object_id="4711")

    def test_create_remote_content_object_reuses_remote_object_class(self):
        remote_object_class = Mock()
        content_type = Mock(pk=9)
        content_type.model_class.return_value = remote_object_class
        remote_object_classes = {}

        MigrateCommand._create_remote_content_object(content_type, "4711", remote_object_classes)
        MigrateCommand._create_remote_content_object(content_type, "4712", remote_object_classes)

        content_type.model_class.assert_called_once_with()
        assert remote_object_class.call_args_list == [
            call(content_type=content_type, object_id="4711"),
            call(content_type=content_type, object_id="4712"),
        ]


# =============================================================================
# TestAssignmentModelsAndCollectUniqueIds
# =============================================================================


class TestAssignmentModelsAndCollectUniqueIds:
    @pytest.mark.parametrize(
        ('assignment_type', 'assignment_model'),
        [
            ('user', RoleUserAssignment),
            ('team', RoleTeamAssignment),
        ],
    )
    def test_get_assignment_model(self, assignment_type, assignment_model):
        assert MigrateCommand()._get_assignment_model(assignment_type) is assignment_model

    def test_get_actor_model_rejects_unknown_assignment_type(self):
        with pytest.raises(ValueError, match="assignment_type must be 'user' or 'team'"):
            MigrateCommand()._get_actor_model("group")

    def test_extracts_all_fields(self):
        u1, u2 = uuid.uuid4(), uuid.uuid4()
        obj1, obj2 = uuid.uuid4(), uuid.uuid4()
        results = [
            {"user_ansible_id": str(u1), "role_definition": "Role A", "object_ansible_id": str(obj1)},
            {"user_ansible_id": str(u2), "role_definition": "Role B", "object_ansible_id": str(obj2)},
            {"user_ansible_id": str(u1), "role_definition": "Role A", "object_ansible_id": None},
        ]
        assert MigrateCommand._collect_unique_ids(results, "user_ansible_id") == AssignmentPageReferences(
            {"Role A", "Role B"}, {str(u1), str(u2)}, {str(obj1), str(obj2)}
        )

    def test_malformed_uuids_are_excluded(self):
        """Malformed ansible_ids would crash the page-level Resource lookup
        (UUIDField ``__in`` filter), so they are left out of the lookup sets;
        per-item resolution still sees the raw value and records a skip."""
        good = uuid.uuid4()
        results = [
            {"user_ansible_id": "not-a-uuid", "role_definition": "Role A", "object_ansible_id": "also-not-a-uuid"},
            {"user_ansible_id": str(good), "role_definition": "Role B", "object_ansible_id": None},
        ]
        assert MigrateCommand._collect_unique_ids(results, "user_ansible_id") == AssignmentPageReferences({"Role A", "Role B"}, {str(good)}, set())

    def test_empty_results(self):
        assert MigrateCommand._collect_unique_ids([], "user_ansible_id") == AssignmentPageReferences(set(), set(), set())

    def test_skips_none_values(self):
        results = [
            {"user_ansible_id": None, "role_definition": None, "object_ansible_id": None},
        ]
        assert MigrateCommand._collect_unique_ids(results, "user_ansible_id") == AssignmentPageReferences(set(), set(), set())

    def test_team_actor_field(self):
        t1 = uuid.uuid4()
        results = [
            {"team_ansible_id": str(t1), "role_definition": "Role A", "object_ansible_id": None},
        ]
        assert MigrateCommand._collect_unique_ids(results, "team_ansible_id").actor_ansible_ids == {str(t1)}


class TestGetResourceMap:
    def test_empty_ids_produce_empty_resource_map(self):
        with patch(f"{MODULE_PATH}.Resource.objects.filter") as mock_filter:
            mock_filter.return_value.select_related.return_value = []
            assert MigrateCommand._get_resource_map(set()) == {}

        mock_filter.assert_called_once_with(ansible_id__in=set())

    def test_resources_are_keyed_by_ansible_id(self):
        resource = Mock(ansible_id=uuid.uuid4())
        with patch(f"{MODULE_PATH}.Resource.objects.filter") as mock_filter:
            mock_filter.return_value.select_related.return_value = [resource]

            result = MigrateCommand._get_resource_map({str(resource.ansible_id)})

        mock_filter.assert_called_once_with(ansible_id__in={str(resource.ansible_id)})
        assert result == {str(resource.ansible_id): resource}


# =============================================================================
# TestAssignmentResolution
# =============================================================================


@pytest.mark.django_db
class TestAssignmentResolution:
    def _make_cmd(self):
        cmd = MigrateCommand()
        cmd.stdout = Mock()
        cmd.stderr = Mock()
        return cmd

    def test_missing_actor_returns_none(self):
        cmd = self._make_cmd()
        item = {"user_ansible_id": None, "role_definition": "Some Role"}
        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {}, {})
        assert result is None

    def test_missing_role_returns_none(self):
        cmd = self._make_cmd()
        item = {"user_ansible_id": "u1", "role_definition": None}
        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {}, {})
        assert result is None

    def test_missing_actor_and_role_reports_both_fields(self):
        cmd = self._make_cmd()
        item = {"user_ansible_id": None, "role_definition": None}

        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {}, {})

        assert result is None
        assert cmd.skip_counters == {"missing actor and role definition": 1}
        assert "missing actor and role definition" in cmd.stderr.write.call_args[0][0]

    def test_role_and_actor_reference_has_named_fields(self):
        cmd = self._make_cmd()
        rd = Mock()
        item = {"user_ansible_id": "u1", "role_definition": "TestRole"}

        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {"TestRole": rd}, {"u1": _user_actor_resource()})

        assert result == ResolvedActorReference(role_definition=rd, actor_ansible_id="u1")

    def test_resolved_assignment_exposes_role_semantics(self):
        global_role_definition = Mock(content_type=None)
        object_content_type = Mock()
        object_role_definition = Mock(content_type=object_content_type)

        global_assignment = ResolvedAssignment(global_role_definition, "u1", None, None)
        object_assignment = ResolvedAssignment(object_role_definition, "u1", "42", "object-uuid")

        assert global_assignment.is_global
        assert global_assignment.content_type is None
        assert not object_assignment.is_global
        assert object_assignment.content_type is object_content_type

    def test_assignment_object_reference_is_hashable(self):
        known_object_ansible_ids = {AssignmentObjectReference(content_type_id=42, object_id="99"): "object-uuid"}

        assert known_object_ansible_ids[AssignmentObjectReference(content_type_id=42, object_id="99")] == "object-uuid"

    def test_unknown_role_returns_none_and_warns(self):
        cmd = self._make_cmd()
        item = {"user_ansible_id": "u1", "role_definition": "FakeRole"}
        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {}, {})
        assert result is None
        cmd.stderr.write.assert_called_once()
        assert "Unable to find role definition 'FakeRole'" in cmd.stderr.write.call_args[0][0]

    def test_unknown_actor_returns_none_and_warns(self):
        cmd = self._make_cmd()
        rd = Mock()
        item = {"user_ansible_id": "u-missing", "role_definition": "TestRole"}
        result = cmd._resolve_role_and_actor_reference(item, "user_ansible_id", "user", {"TestRole": rd}, {})
        assert result is None
        assert "Unable to find user with ansible_id u-missing" in cmd.stderr.write.call_args[0][0]

    def test_missing_actor_reference_returns_none(self):
        cmd = self._make_cmd()

        result = cmd._resolve_object_target({}, None, "user", {})

        assert result is None

    def test_global_assignment_classified(self):
        cmd = self._make_cmd()
        rd = Mock(content_type=None)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": None, "object_id": None}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {})
        assert result == ResolvedAssignment(rd, "u1", None, None)

    def test_object_assignment_by_ansible_id(self):
        cmd = self._make_cmd()
        ct = Mock(is_remote=False)
        rd = Mock(content_type=ct)
        object_ansible_id = str(uuid.uuid4())
        obj_resource = Mock(object_id=99, content_type=ct)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": object_ansible_id, "object_id": None}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {object_ansible_id: obj_resource})
        assert result == ResolvedAssignment(rd, "u1", "99", object_ansible_id)

    def test_object_type_mismatch_with_overlapping_pks_skipped(self):
        """A team UUID on an organization role is skipped, colliding pk or not.

        The resolved Resource's integer object_id is written against the role's
        target model, so a mismatched UUID whose object_id collides with a pk
        in the target table would silently create the wrong-object assignment
        this migration exists to prevent.
        """
        cmd = self._make_cmd()
        org_ct = Mock(is_remote=False, app_label="aap_gateway_api", model="organization")
        team_ct = Mock(app_label="aap_gateway_api", model="team")
        rd = Mock(content_type=org_ct)
        team_ansible_id = str(uuid.uuid4())
        # The team resource's object_id collides with an organization pk
        obj_resource = Mock(content_type=team_ct, object_id="42")
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": team_ansible_id, "object_id": None}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {team_ansible_id: obj_resource})
        assert result is None
        assert cmd.skip_counters["object type mismatch"] == 1

    def test_object_assignment_by_ansible_id_under_system_role_skipped(self):
        """A global role definition with an object_ansible_id is nonsense — skipped."""
        cmd = self._make_cmd()
        rd = Mock(content_type=None)
        obj_resource = Mock(object_id=99)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": "obj1", "object_id": None}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {"obj1": obj_resource})
        assert result is None
        assert "Global role 'TestRole'" in cmd.stderr.write.call_args[0][0]

    def test_object_assignment_by_object_id_remote_imported(self):
        """Remote content types are identified by the remote service's raw pk,
        so an item with only an integer object_id still resolves for them."""
        cmd = self._make_cmd()
        remote_ct = Mock(is_remote=True)
        rd = Mock(content_type=remote_ct)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": None, "object_id": "777"}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {})
        assert result == ResolvedAssignment(rd, "u1", "777", None)

    def test_object_assignment_by_object_id_shared_skipped(self):
        """Objects the gateway hosts (organizations, teams) are identified
        cross-service by ansible_id — a raw remote integer is not a valid
        gateway reference, so the item is skipped with a warning."""
        cmd = self._make_cmd()
        shared_ct = Mock(is_remote=False, model="organization")
        rd = Mock(content_type=shared_ct)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": None, "object_id": "777"}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {})
        assert result is None
        msg = cmd.stderr.write.call_args[0][0]
        assert "has no object_ansible_id" in msg
        assert "777" in msg
        assert "u1" in msg

    def test_object_assignment_by_object_id_under_system_role_skipped(self):
        """A global role definition with a raw object_id is nonsense — skipped."""
        cmd = self._make_cmd()
        rd = Mock(content_type=None)
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": None, "object_id": "777"}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {})
        assert result is None
        assert "Global role 'TestRole'" in cmd.stderr.write.call_args[0][0]

    def test_missing_object_resource_returns_none_and_warns(self):
        cmd = self._make_cmd()
        ct = Mock(is_remote=False)
        rd = Mock(content_type=ct)
        missing_object_ansible_id = str(uuid.uuid4())
        item = {"user_ansible_id": "u1", "role_definition": "TestRole", "object_ansible_id": missing_object_ansible_id, "object_id": None}
        result = cmd._resolve_object_target(item, ResolvedActorReference(role_definition=rd, actor_ansible_id="u1"), "user", {})
        assert result is None
        assert f"Unable to find object with ansible_id {missing_object_ansible_id}" in cmd.stderr.write.call_args[0][0]

    def test_remote_resolver_rejects_gateway_role(self):
        cmd = self._make_cmd()
        role_definition = Mock(content_type=Mock(is_remote=False))

        result = cmd._resolve_remote_object_target(role_definition, "TestRole", "u1", "42", None)

        assert result is None
        assert cmd.skip_counters == {"non-remote role in remote resolver": 1}

    def test_remote_resolver_rejects_empty_object_id(self):
        cmd = self._make_cmd()
        role_definition = Mock(content_type=Mock(is_remote=True))

        result = cmd._resolve_remote_object_target(role_definition, "TestRole", "u1", "", None)

        assert result is None
        assert cmd.skip_counters == {"remote object without object_id": 1}

    def test_remote_resolver_rejects_malformed_object_ansible_id(self):
        cmd = self._make_cmd()
        role_definition = Mock(content_type=Mock(is_remote=True))

        result = cmd._resolve_remote_object_target(role_definition, "TestRole", "u1", "42", "not-a-uuid")

        assert result is None
        assert cmd.skip_counters == {"invalid object_ansible_id": 1}

    def test_gateway_resolver_rejects_remote_role(self):
        cmd = self._make_cmd()
        role_definition = Mock(content_type=Mock(is_remote=True))

        result = cmd._resolve_object_by_uuid(role_definition, "TestRole", "u1", "user", str(uuid.uuid4()), {})

        assert result is None
        assert cmd.skip_counters == {"remote role in gateway resolver": 1}

    def test_gateway_resolver_rejects_malformed_object_ansible_id(self):
        cmd = self._make_cmd()
        role_definition = Mock(content_type=Mock(is_remote=False))

        result = cmd._resolve_object_by_uuid(role_definition, "TestRole", "u1", "user", "not-a-uuid", {})

        assert result is None
        assert cmd.skip_counters == {"invalid object_ansible_id": 1}


# =============================================================================
# TestRaiseFetchError
# =============================================================================


class TestRaiseFetchError:
    def test_includes_response_body(self):
        resp = Mock(status_code=500)
        resp.text = "Internal Server Error: connection pool exhausted"

        with pytest.raises(RuntimeError, match="connection pool exhausted"):
            MigrateCommand._raise_fetch_error(resp, "user", 3)

    def test_handles_missing_response_text(self):
        resp = Mock(status_code=502)
        type(resp).text = property(lambda self: (_ for _ in ()).throw(AttributeError("no text")))

        with pytest.raises(RuntimeError, match="HTTP 502"):
            MigrateCommand._raise_fetch_error(resp, "team", 1)


# =============================================================================
# TestGetRoleDefinitionsToExclude
# =============================================================================


class TestGetRoleDefinitionsToExclude:
    def test_controller_excludes_nothing(self):
        result = MigrateCommand._get_role_definitions_to_exclude("controller")
        assert result == []

    def test_hub_excludes_shared_except_team_member(self):
        result = MigrateCommand._get_role_definitions_to_exclude("hub")
        assert "Team Member" not in result
        assert "Organization Admin" in result
        assert "Platform Auditor" in result

    def test_eda_excludes_all_shared(self):
        result = MigrateCommand._get_role_definitions_to_exclude("eda")
        assert "Team Member" in result
        assert "Organization Admin" in result
        assert "Platform Auditor" in result
        assert "Team Admin" in result
        assert "Organization Member" in result

    def test_unknown_service_excludes_all_shared(self):
        result = MigrateCommand._get_role_definitions_to_exclude("unknown")
        assert len(result) == 5


# =============================================================================
# Integration tests for role assignment migration with live services
# =============================================================================


@pytest.fixture
def migration_service_controller_roles(patched_resource_client, service_api_route_controller, ensure_jwt_keys):
    proc = launch_test_service(svc_route=service_api_route_controller, fixture="migration_tests_controller_roles")
    yield service_api_route_controller
    kill_test_service(proc)


@pytest.fixture
def migration_service_controller_roles_paginated(patched_resource_client, service_api_route_controller, ensure_jwt_keys):
    proc = launch_test_service(
        svc_route=service_api_route_controller,
        fixture="migration_tests_controller_roles_pagination",
        page_size=10,
    )
    yield service_api_route_controller
    kill_test_service(proc)


@pytest.fixture
def migration_service_controller_roles_duplicate_teams(patched_resource_client, service_api_route_controller, ensure_jwt_keys):
    proc = launch_test_service(
        svc_route=service_api_route_controller,
        fixture="migration_tests_controller_roles_duplicate_teams",
    )
    yield service_api_route_controller
    kill_test_service(proc)


@pytest.fixture
def migration_service_controller_roles_remoteobject(patched_resource_client, service_api_route_controller, ensure_jwt_keys):
    proc = launch_test_service(
        svc_route=service_api_route_controller,
        fixture="migration_tests_controller_roles_remoteobject",
    )
    yield service_api_route_controller
    kill_test_service(proc)


@pytest.fixture
def migration_service_hub_roles(patched_resource_client, service_api_route_hub, ensure_jwt_keys):
    proc = launch_test_service(
        svc_route=service_api_route_hub,
        fixture="migration_tests_hub_roles",
        svc_type="galaxy",
    )
    yield service_api_route_hub
    kill_test_service(proc)


@pytest.mark.django_db
def test_controller_role_assignment_migration(migration_service_controller_roles, admin_user, admin_api_client, patched_resource_client):
    """Test that role assignments in controller are migrated"""
    service_client = patched_resource_client(service=migration_service_controller_roles, user=admin_user, raise_if_bad_request=True)

    call_command("migrate_service_data", username=admin_user.username)
    assert_all_resources_synced(admin_api_client, migration_service_controller_roles, service_client)

    for assignment in (
        ('controller-organization-admin', 'Organization Admin', 'controller-admin-organization'),
        ('controller-organization-member', 'Organization Member', 'controller-member-organization'),
        ('controller-team-admin', 'Team Admin', 'controller-admin-team'),
        ('controller-team-member', 'Team Member', 'controller-member-team'),
        ('controller-platform-auditor', 'Platform Auditor', None),
        ('controller-dummy-user', 'controller-dummy-role', 'controller-dummy-organization'),
    ):
        assert _user_assignment_exists(assignment[0], assignment[1], assignment[2])

    # Object-scoped imports for objects the gateway hosts must persist the
    # object's ansible_id, matching the role_user_assignments API path. Without
    # it, downstream resource_sync falls back to treating the raw gateway
    # integer pk as a local pk on consuming services, revoking legitimate
    # access and granting roles on unrelated objects.
    from ansible_base.rbac.remote import get_local_resource_services

    local_services = set(get_local_resource_services())
    for assignment in RoleUserAssignment.objects.exclude(object_id=None):
        if assignment.content_type and assignment.content_type.service in local_services:
            assert assignment.object_ansible_id, f"assignment {assignment} is missing object_ansible_id"


@pytest.mark.django_db
def test_controller_role_assignment_migration_reinstall_is_noop(
    migration_service_controller_roles, admin_user, admin_api_client, patched_resource_client, capsys
):
    """Test that running migrate_service_data a second time is a no-op."""
    from aap_gateway_api.models.migrate_data import MigrateServiceDataHasRan

    patched_resource_client(service=migration_service_controller_roles, user=admin_user, raise_if_bad_request=True)
    call_command("migrate_service_data", username=admin_user.username)

    for assignment in (
        ('controller-organization-admin', 'Organization Admin', 'controller-admin-organization'),
        ('controller-organization-member', 'Organization Member', 'controller-member-organization'),
        ('controller-team-admin', 'Team Admin', 'controller-admin-team'),
        ('controller-team-member', 'Team Member', 'controller-member-team'),
        ('controller-platform-auditor', 'Platform Auditor', None),
        ('controller-dummy-user', 'controller-dummy-role', 'controller-dummy-organization'),
    ):
        assert _user_assignment_exists(assignment[0], assignment[1], assignment[2])

    user_assignment_count_after_first_run = RoleUserAssignment.objects.count()
    team_assignment_count_after_first_run = RoleTeamAssignment.objects.count()
    assert user_assignment_count_after_first_run > 0

    MigrateServiceDataHasRan.mark_migration_not_completed()
    capsys.readouterr()

    call_command("migrate_service_data", username=admin_user.username)

    assert RoleUserAssignment.objects.count() == user_assignment_count_after_first_run
    assert RoleTeamAssignment.objects.count() == team_assignment_count_after_first_run

    captured = capsys.readouterr()
    assert "0 assignments created" in captured.out


@pytest.mark.django_db
def test_controller_role_assignment_migration_paginated(migration_service_controller_roles_paginated, admin_user, admin_api_client, patched_resource_client):
    """Test that role assignments in controller are migrated with pagination"""
    assert RoleUserAssignment.objects.filter(user__username='many-assignments-user').count() == 0
    call_command("migrate_service_data", username=admin_user.username)
    assert RoleUserAssignment.objects.filter(user__username='many-assignments-user').count() == 40


@pytest.mark.django_db
def test_controller_role_assignment_migration_duplicate_team_names(
    migration_service_controller_roles_duplicate_teams, admin_user, admin_api_client, patched_resource_client
):
    """Test that role assignments are migrated when duplicate team names exist"""
    assert RoleUserAssignment.objects.filter(user__username='duplicate-teams-user').count() == 0
    call_command("migrate_service_data", username=admin_user.username)
    assert RoleUserAssignment.objects.filter(user__username='duplicate-teams-user').count() == 2


@pytest.mark.django_db
def test_controller_role_assignment_remoteobject(migration_service_controller_roles_remoteobject, admin_user, admin_api_client, patched_resource_client):
    """Test that role assignments referencing remote objects are migrated"""
    assert RoleUserAssignment.objects.filter(user__username='test-user').count() == 0
    assert RoleTeamAssignment.objects.filter(team__name='test-team').count() == 0
    call_command("migrate_service_data", username=admin_user.username)
    assert RoleUserAssignment.objects.filter(user__username='test-user').count() == 1
    rd = RoleUserAssignment.objects.get(user__username='test-user').role_definition
    assert issubclass(rd.content_type.model_class(), RemoteObject)
    # Remote objects are keyed by the remote service's pk and are not resolvable
    # against the gateway's registry, so object_ansible_id stays unset
    assert RoleUserAssignment.objects.get(user__username='test-user').object_ansible_id is None


@pytest.mark.django_db
def test_hub_role_assignment_migration(migration_service_hub_roles, admin_user, admin_api_client, patched_resource_client):
    """Test that role assignments in hub are migrated"""
    service_client = patched_resource_client(service=migration_service_hub_roles, user=admin_user, raise_if_bad_request=True)

    call_command("migrate_service_data", username=admin_user.username)
    assert_all_resources_synced(admin_api_client, migration_service_hub_roles, service_client)

    for assignment in (
        ('hub-team-member', 'Team Member', 'hub-member-team'),
        ('hub-dummy-user', 'hub-dummy-role', 'hub-dummy-organization'),
    ):
        assert _user_assignment_exists(assignment[0], assignment[1], assignment[2])

    for assignment in (
        ('hub-organization-admin', 'Organization Admin', 'hub-admin-organization'),
        ('hub-organization-member', 'Organization Member', 'hub-member-organization'),
        ('hub-team-admin', 'Team Admin', 'hub-admin-team'),
    ):
        assert not _user_assignment_exists(assignment[0], assignment[1], assignment[2])


@pytest.mark.django_db
def test_role_assignment_migration_skips_user_not_found(admin_user, capsys, service_api_route_controller, patched_resource_client):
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
        mock_client.service = service_api_route_controller
        mock_client.user = admin_user
        mock_client.get_service_metadata.return_value.json.return_value = {
            "service_id": str(uuid.uuid4()),
            "service_type": "controller",
        }
        mock_client.list_resources.return_value.json.return_value = {
            "count": 0,
            "results": [],
        }
        invalid_user_ansible_id = str(uuid.uuid4())
        data_resp = Mock(status_code=200)
        data_resp.json.return_value = {
            "count": 1,
            "next": None,
            "results": [
                {
                    "id": 1,
                    "object_ansible_id": None,
                    "content_type": "",
                    "role_definition": "Platform Auditor",
                    "user_ansible_id": invalid_user_ansible_id,
                }
            ],
        }
        empty_resp = Mock(status_code=200)
        empty_resp.json.return_value = {"count": 0, "next": None, "results": []}
        mock_client.list_user_assignments.side_effect = [data_resp, empty_resp]
        mock_client.list_team_assignments.return_value = empty_resp
        mock_client_class.return_value = mock_client

        assert RoleUserAssignment.objects.count() == 0
        call_command("migrate_service_data", username=admin_user.username)
        assert RoleUserAssignment.objects.count() == 0

        captured = capsys.readouterr()
        assert f"Unable to find user with ansible_id {invalid_user_ansible_id}" in captured.err


@pytest.mark.django_db
def test_role_assignment_migration_skips_role_definition_not_found(admin_user, capsys, service_api_route_controller, patched_resource_client):
    from aap_gateway_api.models import User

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
        mock_client.service = service_api_route_controller
        mock_client.user = admin_user
        mock_client.get_service_metadata.return_value.json.return_value = {
            "service_id": str(uuid.uuid4()),
            "service_type": "controller",
        }
        mock_client.list_resources.return_value.json.return_value = {
            "count": 0,
            "results": [],
        }
        test_user = User.objects.create(username='test-user')
        data_resp = Mock(status_code=200)
        data_resp.json.return_value = {
            "count": 1,
            "next": None,
            "results": [
                {
                    "id": 1,
                    "object_ansible_id": None,
                    "content_type": "",
                    "role_definition": "INVALID ROLE DEFINITION",
                    "user_ansible_id": test_user.resource.ansible_id,
                }
            ],
        }
        empty_resp = Mock(status_code=200)
        empty_resp.json.return_value = {"count": 0, "next": None, "results": []}
        mock_client.list_user_assignments.side_effect = [data_resp, empty_resp]
        mock_client.list_team_assignments.return_value = empty_resp
        mock_client_class.return_value = mock_client

        assert RoleUserAssignment.objects.count() == 0
        call_command("migrate_service_data", username=admin_user.username)
        assert RoleUserAssignment.objects.count() == 0

        captured = capsys.readouterr()
        assert "Unable to find role definition 'INVALID ROLE DEFINITION'" in captured.err


@pytest.mark.django_db
def test_role_assignment_migration_skips_object_not_found(admin_user, capsys, service_api_route_controller, patched_resource_client):
    from aap_gateway_api.models import User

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
        mock_client.service = service_api_route_controller
        mock_client.user = admin_user
        mock_client.get_service_metadata.return_value.json.return_value = {
            "service_id": str(uuid.uuid4()),
            "service_type": "controller",
        }
        mock_client.list_resources.return_value.json.return_value = {
            "count": 0,
            "results": [],
        }
        invalid_object_ansible_id = str(uuid.uuid4())
        test_user = User.objects.create(username='test-user')
        data_resp = Mock(status_code=200)
        data_resp.json.return_value = {
            "count": 1,
            "next": None,
            "results": [
                {
                    "id": 1,
                    "object_ansible_id": invalid_object_ansible_id,
                    "content_type": "shared.team",
                    "role_definition": "Team Member",
                    "user_ansible_id": test_user.resource.ansible_id,
                }
            ],
        }
        empty_resp = Mock(status_code=200)
        empty_resp.json.return_value = {"count": 0, "next": None, "results": []}
        mock_client.list_user_assignments.side_effect = [data_resp, empty_resp]
        mock_client.list_team_assignments.return_value = empty_resp
        mock_client_class.return_value = mock_client

        assert RoleUserAssignment.objects.count() == 0
        call_command("migrate_service_data", username=admin_user.username)
        assert RoleUserAssignment.objects.count() == 0

        captured = capsys.readouterr()
        assert f"Unable to find object with ansible_id {invalid_object_ansible_id}" in captured.err


@pytest.mark.django_db
def test_role_assignment_migration_skips_assignment_without_object_ansible_id(admin_user, capsys, service_api_route_controller, patched_resource_client):
    """An assignment referencing an object the gateway hosts only by a remote
    integer pk must be skipped, not imported as a corrupt integer-keyed row."""
    from aap_gateway_api.models import User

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
        mock_client.service = service_api_route_controller
        mock_client.user = admin_user
        mock_client.get_service_metadata.return_value.json.return_value = {
            "service_id": str(uuid.uuid4()),
            "service_type": "controller",
        }
        mock_client.list_resources.return_value.json.return_value = {
            "count": 0,
            "results": [],
        }
        test_user = User.objects.create(username='test-user')
        data_resp = Mock(status_code=200)
        data_resp.json.return_value = {
            "count": 1,
            "next": None,
            "results": [
                {
                    "id": 1,
                    "object_ansible_id": None,
                    "object_id": "4711",
                    "content_type": "shared.team",
                    "role_definition": "Team Member",
                    "user_ansible_id": test_user.resource.ansible_id,
                }
            ],
        }
        empty_resp = Mock(status_code=200)
        empty_resp.json.return_value = {"count": 0, "next": None, "results": []}
        mock_client.list_user_assignments.side_effect = [data_resp, empty_resp]
        mock_client.list_team_assignments.return_value = empty_resp
        mock_client_class.return_value = mock_client

        assert RoleUserAssignment.objects.count() == 0
        call_command("migrate_service_data", username=admin_user.username)
        assert RoleUserAssignment.objects.count() == 0

        captured = capsys.readouterr()
        assert "has no object_ansible_id" in captured.err
