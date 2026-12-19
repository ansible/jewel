from unittest import mock

import pytest

from aap_gateway_api.utils.jwt_cache import JWTSessionCache


def test_jwt_token_cache_expiration_delta(preference_manager):
    """
    Make sure the cache timeout is computed properly from preferences.
    """
    with preference_manager.set_multiple(
        {
            ("proxy", "jwt_expiration_buffer_in_seconds"): 5,
            ("proxy", "gateway_access_token_expiration"): 15,
        }
    ):
        with mock.patch('aap_gateway_api.utils.jwt_cache.cache') as mocked_cache:
            JWTSessionCache.set("abcd", "supersecretkey")

        mocked_call = mocked_cache.mock_calls[0]
        assert mocked_call.args == ("jwt-session-abcd", "supersecretkey")
        assert mocked_call.kwargs["timeout"] == 10


@pytest.mark.django_db
def test_invalidate_jwt_cache_logs_uncached_assignment_user():
    """Assignments that arrive without a preloaded user log the cache miss.

    The bulk assignment writer loads the user along with each assignment; any
    writer that bypasses that (or a deletion) falls back to a per-row user
    lookup. The debug line makes those fallbacks visible in logs.
    """
    from ansible_base.rbac.models import RoleUserAssignment
    from django.db.models.signals import post_delete

    from aap_gateway_api.models import User
    from aap_gateway_api.utils import rbac as rbac_utils

    user = User.objects.create(username="rbac-cache-miss-user")
    assignment = RoleUserAssignment(user=user)

    with mock.patch.object(rbac_utils, "logger") as mock_logger:
        with mock.patch("aap_gateway_api.utils.jwt_cache.invalidate_cached_jwt") as mock_invalidate:
            rbac_utils.invalidate_jwt_cache_on_role_change(sender=RoleUserAssignment, instance=assignment, signal=post_delete)

    args, _ = mock_logger.debug.call_args
    assert "without a preloaded user" in args[0]
    mock_invalidate.assert_called_once_with(user)


@pytest.mark.django_db
def test_invalidate_jwt_cache_managed_user_returns_early():
    """Managed/system users take an early return on the cached path.

    They have no proxy session, so there is no cached JWT to invalidate —
    and the missing-user warning must not fire for this intentional skip.
    """
    from ansible_base.rbac.models import RoleUserAssignment
    from django.db.models.signals import post_save

    from aap_gateway_api.models import User
    from aap_gateway_api.utils import rbac as rbac_utils

    user = User.objects.create(username="rbac-managed-user", managed=True)
    assignment = RoleUserAssignment(user=user)

    with mock.patch("aap_gateway_api.utils.jwt_cache.invalidate_cached_jwt") as mock_invalidate:
        rbac_utils.invalidate_jwt_cache_on_role_change(sender=RoleUserAssignment, instance=assignment, signal=post_save)

    mock_invalidate.assert_not_called()


@pytest.mark.django_db
def test_invalidate_jwt_cache_uses_cached_non_managed_assignment_user():
    """The normal post-save path reuses the preloaded user without a lookup."""
    from ansible_base.rbac.models import RoleUserAssignment
    from django.db.models.signals import post_save

    from aap_gateway_api.models import User
    from aap_gateway_api.utils import rbac as rbac_utils

    user = User.objects.create(username="rbac-cached-user")
    assignment = RoleUserAssignment(user=user)

    with (
        mock.patch.object(rbac_utils.User.objects, "filter") as mock_filter,
        mock.patch("aap_gateway_api.utils.jwt_cache.invalidate_cached_jwt") as mock_invalidate,
    ):
        rbac_utils.invalidate_jwt_cache_on_role_change(sender=RoleUserAssignment, instance=assignment, signal=post_save)

    mock_filter.assert_not_called()
    mock_invalidate.assert_called_once_with(user)


@pytest.mark.django_db
def test_invalidate_jwt_cache_skips_deleted_assignment_user():
    """A cascade-deleted user has no cache entry to invalidate or warn about."""
    from ansible_base.rbac.models import RoleUserAssignment
    from django.db.models.signals import post_delete

    from aap_gateway_api.utils import rbac as rbac_utils

    assignment = RoleUserAssignment(user_id=999999)
    with (
        mock.patch.object(rbac_utils.User.objects, "filter") as mock_filter,
        mock.patch("aap_gateway_api.utils.jwt_cache.invalidate_cached_jwt") as mock_invalidate,
    ):
        mock_filter.return_value.first.return_value = None
        rbac_utils.invalidate_jwt_cache_on_role_change(sender=RoleUserAssignment, instance=assignment, signal=post_delete)

    mock_invalidate.assert_not_called()
