import logging

from ansible_base.rbac.backfill import backfill_object_ansible_id
from django.core.exceptions import FieldDoesNotExist

from aap_gateway_api.signals.migration_utils import get_rollback_migration

logger = logging.getLogger('aap.gateway.signals.assignment_repairs')


def _count_assignments_missing_object_ansible_id(apps, using) -> int:
    """Count assignment rows the backfill could target, across both assignment models."""
    total = 0
    for model_name in ('RoleUserAssignment', 'RoleTeamAssignment'):
        try:
            assignment_model = apps.get_model('dab_rbac', model_name)
            assignment_model._meta.get_field('object_ansible_id')
        except (LookupError, FieldDoesNotExist):
            continue
        total += assignment_model.objects.using(using).filter(object_ansible_id__isnull=True, content_type_id__isnull=False, object_id__isnull=False).count()
    return total


def repair_imported_assignment_uuids(**kwargs) -> None:
    """Backfill UUIDs on role assignments written by the pre-UUID importer."""
    verbosity = kwargs.get('verbosity', 1)
    if 'plan' not in kwargs:
        return

    rollback_migration = get_rollback_migration(kwargs['plan'])
    if rollback_migration is not None:
        if verbosity > 0:
            logger.debug(f"We are rolling back migration {rollback_migration}, no need to repair assignments")
        return

    apps = kwargs.get('apps')
    if apps is None:
        return

    try:
        apps.get_model('dab_rbac', 'RoleUserAssignment')._meta.get_field('object_ansible_id')
    except (LookupError, FieldDoesNotExist):
        logger.debug("object_ansible_id not present in the installed schema; skipping role assignment UUID repair")
        return

    remaining_before = _count_assignments_missing_object_ansible_id(apps, kwargs.get('using')) if verbosity > 0 else 0
    backfill_object_ansible_id(apps, using=kwargs.get('using'))
    if verbosity > 0:
        repaired = remaining_before - _count_assignments_missing_object_ansible_id(apps, kwargs.get('using'))
        if repaired:
            logger.info("Backfilled object_ansible_id on %d role assignment rows during migrate", repaired)
