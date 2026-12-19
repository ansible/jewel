from io import StringIO
from unittest import mock

import pytest
from ansible_base.rbac.models import RoleDefinition
from django.contrib.auth import get_user_model
from django.core.management import call_command

from aap_gateway_api.models import Organization, Preference, ServiceType
from aap_gateway_api.signals.assignment_repairs import repair_imported_assignment_uuids
from aap_gateway_api.signals.migration_utils import get_rollback_migration
from aap_gateway_api.signals.preloaded_data import (
    _run_preload_function,
    create_default_organization,
    create_preload_data,
    remove_console_service_type,
    remove_stale_shared_content_types,
    set_system_user_managed_flag,
    set_system_user_password,
)


class TestCreatePreloadedData:
    @pytest.mark.django_db
    def test_create_default_organization(self):
        Organization.objects.all().delete()
        assert create_default_organization() is True, "We should have created the default organization"
        organization = Organization.objects.get(name='Default')
        first_state = (organization.pk, organization.name, organization.description, organization.managed, organization.modified)
        assert create_default_organization() is False, "We should not have recreated the default organization"
        organization.refresh_from_db()
        assert (
            organization.pk,
            organization.name,
            organization.description,
            organization.managed,
            organization.modified,
        ) == first_state, "Default organization state should remain unchanged"

    @pytest.mark.django_db
    def test_set_system_user_password(self):
        """set_system_user_password returns True when password was usable, False when already unusable."""
        from ansible_base.lib.utils.models import get_system_user

        # Ensure the system user starts with a usable password
        system_user = get_system_user()
        system_user.set_password("temporary")
        system_user.save()

        assert set_system_user_password() is True, "Should set unusable password on first call"
        system_user.refresh_from_db()
        first_state = (system_user.pk, system_user.password, system_user.managed, system_user.modified)
        assert system_user.has_usable_password() is False
        assert set_system_user_password() is False, "Should be a no-op when password is already unusable"
        system_user.refresh_from_db()
        assert (system_user.pk, system_user.password, system_user.managed, system_user.modified) == first_state, "System user state should remain unchanged"

    @pytest.mark.django_db
    def test_default_org_created_by_default(self):
        org = Organization.objects.filter(name='Default')
        assert org

    @pytest.mark.django_db
    def test_set_system_user_managed_flag(self):
        from ansible_base.lib.utils.models import get_system_user

        system_user = get_system_user()
        system_user.managed = False
        system_user.save()
        assert set_system_user_managed_flag() is True, "Should set managed=True when unset"
        system_user.refresh_from_db()
        first_state = (system_user.pk, system_user.managed, system_user.password, system_user.modified)
        assert system_user.managed is True
        assert set_system_user_managed_flag() is False, "Should be no-op when already managed"
        system_user.refresh_from_db()
        assert (system_user.pk, system_user.managed, system_user.password, system_user.modified) == first_state, (
            "Managed system user state should remain unchanged"
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize('actor_fixture', ['admin_user', 'team'])
    def test_noop_migrate_repairs_existing_assignment(self, actor_fixture, request, organization):
        actor = request.getfixturevalue(actor_fixture)
        role = RoleDefinition.objects.get(name='Organization Member')
        assignment = role.give_permission(actor, organization)
        type(assignment).objects.filter(pk=assignment.pk).update(object_ansible_id=None)

        for _ in range(2):
            output = StringIO()
            call_command('migrate', interactive=False, stdout=output)
            assert 'No migrations to apply' in output.getvalue()
            assignment.refresh_from_db()
            assert assignment.object_ansible_id == organization.resource.ansible_id

    @pytest.mark.django_db
    def test_immediate_return_if_no_plan(self):
        Organization.objects.all().delete()
        create_preload_data()
        assert 0 == Organization.objects.count()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "verbosity",
        [
            0,
            1,
        ],
    )
    def test_no_run_on_rollback(self, verbosity, expected_log):
        Organization.objects.all().delete()
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'debug', 'We are rolling back migration', assert_not_called=(not verbosity)):
            create_preload_data(verbosity=verbosity, plan=[('0000', False), ('0001', True)])
        assert 0 == Organization.objects.count()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "verbosity,log_level",
        [
            (0, 'error'),
            (1, 'error'),
            (2, 'exception'),
        ],
    )
    def test_exception_raised_during_create(self, verbosity, log_level, expected_log):
        mock_function = mock.MagicMock()
        mock_function.__name__ = 'create_default_organization'
        mock_function.side_effect = Exception('Failed')
        with mock.patch('aap_gateway_api.signals.preloaded_data.create_default_organization', mock_function):
            with expected_log('aap_gateway_api.signals.preloaded_data.logger', log_level, 'Failed to'):
                create_preload_data(verbosity=verbosity, plan=[('0000', False)])

    @pytest.mark.django_db
    def test_remove_console_service_type(self):
        """remove_console_service_type deletes console ServiceType and RED_HAT_CONSOLE_URL preference."""
        ServiceType.objects.get_or_create(name="console")
        Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").delete()
        Preference.objects.bulk_create([Preference(section="analytics", name="RED_HAT_CONSOLE_URL", raw_value="https://console.redhat.com")])

        assert remove_console_service_type() is True, "Should delete existing records"
        assert not ServiceType.objects.filter(name="console").exists()
        assert not Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").exists()

    @pytest.mark.django_db
    def test_remove_console_service_type_idempotent(self):
        """remove_console_service_type is a no-op when records don't exist."""
        ServiceType.objects.filter(name="console").delete()
        Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").delete()

        assert remove_console_service_type() is False, "Should return False when nothing to delete"

    @pytest.mark.django_db
    def test_remove_console_service_type_only_service_type(self):
        """remove_console_service_type handles case where only ServiceType exists."""
        Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").delete()
        ServiceType.objects.get_or_create(name="console")

        assert remove_console_service_type() is True
        assert not ServiceType.objects.filter(name="console").exists()

    @pytest.mark.django_db
    def test_remove_console_service_type_only_preference(self):
        """remove_console_service_type handles case where only Preference exists."""
        ServiceType.objects.filter(name="console").delete()
        Preference.objects.bulk_create([Preference(section="analytics", name="RED_HAT_CONSOLE_URL", raw_value="https://console.redhat.com")])

        assert remove_console_service_type() is True
        assert not Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").exists()

    @pytest.mark.django_db
    def test_remove_console_service_type_via_preload_data(self):
        """remove_console_service_type is wired into create_preload_data function_order."""
        ServiceType.objects.get_or_create(name="console")
        Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").delete()
        Preference.objects.bulk_create([Preference(section="analytics", name="RED_HAT_CONSOLE_URL", raw_value="https://console.redhat.com")])

        create_preload_data(verbosity=0, plan=[('0000', False)])

        assert not ServiceType.objects.filter(name="console").exists()
        assert not Preference.objects.filter(section="analytics", name="RED_HAT_CONSOLE_URL").exists()

    def test_remove_console_service_type_lookup_error(self):
        """remove_console_service_type returns False when models are not available."""
        with mock.patch('aap_gateway_api.signals.preloaded_data.global_apps.get_model', side_effect=LookupError):
            assert remove_console_service_type() is False

    @pytest.mark.django_db
    def test_remove_console_service_type_cascade_warning(self, expected_log):
        """remove_console_service_type logs warning when ServiceClusters will be cascade-deleted."""
        from aap_gateway_api.models import ServiceCluster

        st, _ = ServiceType.objects.get_or_create(name="console")
        ServiceCluster.objects.create(name="test-console-cluster", service_type=st)

        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'warning', 'Cascade-deleting'):
            assert remove_console_service_type() is True
        assert not ServiceType.objects.filter(name="console").exists()
        assert not ServiceCluster.objects.filter(name="test-console-cluster").exists()

    @pytest.mark.django_db
    def test_remove_console_service_type_cascade_check_exception(self):
        """remove_console_service_type handles cascade check failures gracefully."""
        ServiceType.objects.get_or_create(name="console")

        with mock.patch.object(
            ServiceType.objects.filter(name="console").__class__,
            'values_list',
            side_effect=Exception("query error"),
        ):
            assert remove_console_service_type() is True
        assert not ServiceType.objects.filter(name="console").exists()

    @pytest.mark.django_db
    def test_remove_console_service_type_logs_removed_action(self, expected_log):
        """create_preload_data logs 'Removed' action for remove_ functions."""
        ServiceType.objects.get_or_create(name="console")

        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'debug', 'Removed'):
            create_preload_data(verbosity=1, plan=[('0000', False)])

    @staticmethod
    def _next_ct_id():
        """Return an ID that won't collide with rows created by create_DAB_contenttypes."""
        from ansible_base.rbac.models import DABContentType
        from django.db.models import Max

        return (DABContentType.objects.aggregate(Max('id'))['id__max'] or 0) + 1

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types(self):
        """remove_stale_shared_content_types deletes shared content types with invalid app_label."""
        from ansible_base.rbac.models import DABContentType

        DABContentType.objects.create(id=self._next_ct_id(), service='shared', app_label='core', model='user')
        assert remove_stale_shared_content_types() is True
        assert not DABContentType.objects.filter(service='shared', app_label='core', model='user').exists()

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types_preserves_valid(self):
        """remove_stale_shared_content_types does not delete content types with valid app_label."""
        from ansible_base.rbac.models import DABContentType

        valid_ct = DABContentType.objects.get(service='shared', model='organization')
        assert 'aap_gateway_api' == valid_ct.app_label
        assert remove_stale_shared_content_types() is False
        assert DABContentType.objects.filter(pk=valid_ct.pk).exists()

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types_idempotent(self):
        """remove_stale_shared_content_types is a no-op when no stale records exist."""
        assert remove_stale_shared_content_types() is False

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types_ignores_non_shared(self):
        """remove_stale_shared_content_types only targets service='shared' rows."""
        from ansible_base.rbac.models import DABContentType

        ct = DABContentType.objects.create(id=self._next_ct_id(), service='eda', app_label='core', model='activation')
        assert remove_stale_shared_content_types() is False
        assert DABContentType.objects.filter(pk=ct.pk).exists()

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types_via_preload_data(self):
        """remove_stale_shared_content_types is wired into create_preload_data function_order."""
        from ansible_base.rbac.models import DABContentType

        DABContentType.objects.create(id=self._next_ct_id(), service='shared', app_label='core', model='user')
        create_preload_data(verbosity=0, plan=[('0000', False)])
        assert not DABContentType.objects.filter(service='shared', app_label='core', model='user').exists()

    @pytest.mark.django_db
    def test_remove_stale_shared_content_types_logs_warning(self, expected_log):
        """remove_stale_shared_content_types logs a warning for each removed row."""
        from ansible_base.rbac.models import DABContentType

        DABContentType.objects.create(id=self._next_ct_id(), service='shared', app_label='core', model='user')
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'warning', 'Removing stale shared content type'):
            remove_stale_shared_content_types()


class TestGetRollbackMigration:
    def test_returns_first_rolled_back_migration(self):
        plan = [('0001_initial', False), ('0002_auto', True)]
        assert '0002_auto' == get_rollback_migration(plan)

    def test_returns_none_when_not_rolled_back(self):
        plan = [('0001_initial', False), ('0002_auto', False)]
        assert get_rollback_migration(plan) is None

    def test_returns_none_for_empty_plan(self):
        assert get_rollback_migration([]) is None


class TestRunPreloadFunction:
    def test_successful_function_with_created_true(self, expected_log):
        func = mock.MagicMock(return_value=True)
        func.__name__ = 'create_default_organization'
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'debug', 'Created'):
            _run_preload_function(func, verbosity=1)
        func.assert_called_once()

    def test_successful_function_set_action(self, expected_log):
        func = mock.MagicMock(return_value=True)
        func.__name__ = 'set_system_user_password'
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'debug', 'Set'):
            _run_preload_function(func, verbosity=1)

    def test_successful_function_with_created_false(self, expected_log):
        func = mock.MagicMock(return_value=False)
        func.__name__ = 'create_default_organization'
        with expected_log(
            'aap_gateway_api.signals.preloaded_data.logger',
            'debug',
            'Created',
            assert_not_called=True,
        ):
            _run_preload_function(func, verbosity=1)

    def test_verbose_logging(self, expected_log):
        func = mock.MagicMock(return_value=False)
        func.__name__ = 'create_default_organization'
        with expected_log(
            'aap_gateway_api.signals.preloaded_data.logger',
            'info',
            'Running create_default_organization',
        ):
            _run_preload_function(func, verbosity=2)

    def test_exception_error_log(self, expected_log):
        func = mock.MagicMock(side_effect=Exception('boom'))
        func.__name__ = 'create_default_organization'
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'error', 'Failed to'):
            _run_preload_function(func, verbosity=0)

    def test_exception_exception_log(self, expected_log):
        func = mock.MagicMock(side_effect=Exception('boom'))
        func.__name__ = 'create_default_organization'
        with expected_log('aap_gateway_api.signals.preloaded_data.logger', 'exception', 'Failed to'):
            _run_preload_function(func, verbosity=2)


class TestRepairAssignmentResourceIds:
    """The migrate-time backfill that heals assignment rows written NULL by
    the pre-fix importer (the highest-severity customer scenario)."""

    @pytest.mark.django_db
    def test_migrate_repairs_missing_object_ansible_id(self, expected_log):
        """Rows written NULL are healed by a plain migrate invocation, and the
        repair is visible in the log as a support-facing marker."""
        from ansible_base.rbac.models import DABContentType, RoleDefinition, RoleUserAssignment

        org = Organization.objects.create(name="repair-test-org")
        user = get_user_model().objects.create(username="repair-test-user")
        ct = DABContentType.objects.get_for_model(Organization)
        rd, _ = RoleDefinition.objects.get_or_create(name="Test Repair Org Role", defaults={"managed": False, "content_type": ct})
        assignment = rd.give_permission(user, org)
        RoleUserAssignment.objects.filter(pk=assignment.pk).update(object_ansible_id=None)

        with expected_log(
            'aap_gateway_api.signals.assignment_repairs.logger',
            'info',
            # logger.info is called with lazy % formatting, so match the template
            'Backfilled object_ansible_id on %d role assignment rows during migrate',
        ):
            call_command("migrate", verbosity=1, interactive=False)

        assignment.refresh_from_db()
        assert assignment.object_ansible_id == org.resource.ansible_id

    @pytest.mark.django_db
    def test_no_repair_log_without_null_rows(self, expected_log):
        """A clean database logs no repair marker."""
        from django.apps import apps as global_apps

        with expected_log(
            'aap_gateway_api.signals.assignment_repairs.logger',
            'info',
            'Backfilled',
            assert_not_called=True,
        ):
            repair_imported_assignment_uuids(apps=global_apps, using=None, verbosity=1, plan=[])

    def test_repair_skipped_logs_debug_when_field_missing(self, expected_log):
        """When the installed schema predates object_ansible_id the repair is a
        logged no-op instead of a silent one."""

        class FakeApps:
            def get_model(self, app_label, model_name):
                raise LookupError(f"No model {app_label}.{model_name}")

        with expected_log(
            'aap_gateway_api.signals.assignment_repairs.logger',
            'debug',
            'skipping role assignment UUID repair',
        ):
            repair_imported_assignment_uuids(apps=FakeApps(), using=None, verbosity=1, plan=[])

    def test_repair_skipped_logs_debug_when_rolling_back(self, expected_log):
        """Rollback migrations do not run the assignment UUID backfill."""
        from django.apps import apps as global_apps

        with expected_log(
            'aap_gateway_api.signals.assignment_repairs.logger',
            'debug',
            'no need to repair assignments',
        ):
            repair_imported_assignment_uuids(apps=global_apps, using=None, verbosity=1, plan=[('0001_initial', True)])

    def test_repair_returns_without_apps(self):
        """A post-migrate signal without historical models cannot perform repair."""
        assert repair_imported_assignment_uuids(verbosity=1, plan=[]) is None

    def test_count_skips_assignment_models_without_uuid_field(self):
        """The count helper ignores assignment models from older DAB schemas."""
        from django.core.exceptions import FieldDoesNotExist

        from aap_gateway_api.signals.assignment_repairs import _count_assignments_missing_object_ansible_id

        class FakeMeta:
            def get_field(self, field_name):
                raise FieldDoesNotExist(field_name)

        class FakeModel:
            _meta = FakeMeta()

        class FakeApps:
            def get_model(self, app_label, model_name):
                return FakeModel()

        assert _count_assignments_missing_object_ansible_id(FakeApps(), None) == 0
