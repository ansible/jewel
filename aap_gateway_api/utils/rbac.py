import functools
import logging

from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment
from ansible_base.rbac.policies import can_view_all_users
from ansible_base.rbac.triggers import dab_rbac_assignments_created
from django.apps import apps
from django.conf import settings
from django.db.models import QuerySet
from django.db.models.signals import post_delete
from django.dispatch import receiver

from aap_gateway_api.models import User

logger = logging.getLogger('aap.gateway.utils.rbac')


def is_global_role(role_definition: RoleDefinition) -> bool:
    """Return whether a role definition applies globally instead of to an object."""
    return role_definition.content_type is None


def is_remote_role(role_definition: RoleDefinition) -> bool:
    """Return whether a role definition targets an object owned by another service."""
    return not is_global_role(role_definition) and role_definition.content_type.is_remote


@functools.cache
def get_platform_auditor_role():
    from ansible_base.rbac.models import RoleDefinition

    return RoleDefinition.objects.managed.platform_auditor


@receiver(dab_rbac_assignments_created)
def invalidate_jwt_cache_on_bulk_assignment(sender, assignments, **kwargs):
    """
    Invalidate the JWT cache for users granted a direct role via the bulk pipeline.

    DAB fires ``dab_rbac_assignments_created`` once per bulk-assignment batch (every
    grant path, including the JWT/SSO claims path ``save_user_claims`` and global
    roles). The batch's ``assignments`` may mix ``RoleUserAssignment`` and
    ``RoleTeamAssignment`` instances; only direct user assignments change a user's
    ``claims_hash``, so ``RoleTeamAssignment`` entries are ignored. This replaces the
    former per-row ``post_save`` receiver ahead of DAB removing its ``_fire_post_save``
    shim.
    """
    from aap_gateway_api.utils.jwt_cache import invalidate_cached_jwt

    user_ids = {assignment.user_id for assignment in assignments if isinstance(assignment, RoleUserAssignment)}
    if not user_ids:
        return

    for user in User.objects.filter(pk__in=user_ids):
        invalidate_cached_jwt(user)


@receiver(post_delete, sender=RoleUserAssignment)
def invalidate_jwt_cache_on_role_change(sender, instance, signal=None, **kwargs):
    """
    Invalidate the JWT cache when a user's role assignment is removed.

    The removal path still fires the native ``post_delete`` signal under
    ``QuerySet.delete()`` and is unaffected by the DAB ``_fire_post_save`` shim
    removal, so it is left on the native signal (only the create/grant path migrated
    to the bulk signal).
    """
    from aap_gateway_api.utils.jwt_cache import invalidate_cached_jwt

    if signal is post_save and sender._meta.get_field('user').is_cached(instance):
        # The bulk assignment writer loads the user along with the assignment.
        user = instance.user
        if user is not None and user.managed:
            # Managed/system users have no proxy session, so there is no cached
            # JWT to invalidate — return early instead of issuing the
            # missing-user warning below.
            return
    else:
        # The user was not preloaded on the assignment instance (e.g. post_delete,
        # or a writer that bypasses the bulk pipeline's select_related). Surface
        # the cache miss so unexpected writers are visible in logs.
        logger.debug(
            "RoleUserAssignment pk=%s (user_id=%s) arrived without a preloaded user; JWT cache invalidation required a user lookup",
            instance.pk,
            instance.user_id,
        )
        user = User.objects.filter(pk=instance.user_id).first()
    if user is None:
        return
    invalidate_cached_jwt(user)


def visible_teams(request_user, queryset=None) -> QuerySet:
    """Gives a queryset of teams that another user should be able to view"""
    team_cls = permission_registry.team_model

    if not getattr(request_user, "is_authenticated", False):
        return team_cls.objects.none()

    org_cls = apps.get_model(settings.ANSIBLE_BASE_ORGANIZATION_MODEL)

    if can_view_all_users(request_user):
        if queryset is not None:
            return queryset
        else:
            return team_cls.objects.all()

    # Teams belong directly to organizations via ForeignKey, so filter by visible organizations
    visible_org_ids = org_cls.access_ids_qs(request_user, 'view')
    if queryset is None:
        queryset = team_cls.objects

    queryset = queryset.filter(organization_id__in=visible_org_ids)
    return queryset.distinct()
