import pytest
from ansible_base.rbac.models import RoleDefinition
from django.core.cache import cache

from aap_gateway_api.models import Organization, Team, User
from aap_gateway_api.utils.jwt_cache import JWT_SESSION_PREFIX, JWTSessionCache


def _prime_cache(user):
    """Seed a cached JWT for the user, bypassing preference-based timeouts."""
    cache.set(JWT_SESSION_PREFIX + str(user.pk), "cached-token")


@pytest.mark.django_db
class TestInvalidateJwtCacheOnBulkAssignment:
    def test_grant_direct_role_invalidates_cached_jwt(self):
        """
        Granting a direct user role via the bulk/JWT pipeline fires
        dab_rbac_assignments_created, which must drop that user's cached gateway JWT
        so the next request re-mints a token with the current claims_hash.
        """
        org = Organization.objects.create(name='Test Org')
        user = User.objects.create(username='grantee')
        _prime_cache(user)
        assert JWTSessionCache.get(user.pk) == "cached-token"  # sanity

        org_member_rd = RoleDefinition.objects.get(name='Organization Member')
        org_member_rd.give_permission(user, org)  # fires dab_rbac_assignments_created

        assert JWTSessionCache.get(user.pk) is None

    def test_grant_team_role_does_not_invalidate_user_cache(self):
        """
        Team assignments (RoleTeamAssignment) do not change a user's claims_hash, so
        the bulk handler must ignore them and leave cached user JWTs untouched.
        """
        org = Organization.objects.create(name='Test Org')
        team = Team.objects.create(name='Test Team', organization=org)
        user = User.objects.create(username='team-member')
        _prime_cache(user)
        assert JWTSessionCache.get(user.pk) == "cached-token"  # sanity

        org_member_rd = RoleDefinition.objects.get(name='Organization Member')
        org_member_rd.give_permission(team, org)  # RoleTeamAssignment, not RoleUserAssignment

        assert JWTSessionCache.get(user.pk) == "cached-token"

    def test_remove_direct_role_invalidates_cached_jwt(self):
        """
        The removal path stays on the native post_delete receiver; removing a direct
        user role must still drop that user's cached gateway JWT.
        """
        org = Organization.objects.create(name='Test Org')
        user = User.objects.create(username='revokee')

        org_member_rd = RoleDefinition.objects.get(name='Organization Member')
        org_member_rd.give_permission(user, org)

        _prime_cache(user)
        assert JWTSessionCache.get(user.pk) == "cached-token"  # sanity

        org_member_rd.remove_permission(user, org)

        assert JWTSessionCache.get(user.pk) is None
