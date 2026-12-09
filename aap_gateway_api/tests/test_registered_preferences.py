"""Tests for preferences registered by aap_gateway_api.registered_preferences."""

import json

import pytest
from ansible_base.authentication.jwk_client import DEFAULT_JWKS_REFRESH_COOLDOWN_SECONDS, MAX_JWKS_REFRESH_COOLDOWN_SECONDS
from ansible_base.lib.utils.response import get_relative_url
from django.test import override_settings
from rest_framework import status

from aap_gateway_api.models import Preference
from aap_gateway_api.preferences.registry import gateway_preference_registry


class TestJWKSRefreshCooldownPreference:
    """Tests for the configurable forced JWKS refresh cooldown."""

    section = "authentication"
    name = "jwks_refresh_cooldown_seconds"

    def test_preference_is_registered_with_safe_bounds(self):
        preference = gateway_preference_registry.get(self.name, self.section)

        assert preference.default == DEFAULT_JWKS_REFRESH_COOLDOWN_SECONDS
        assert preference.min_value == 0
        assert preference.max_value == MAX_JWKS_REFRESH_COOLDOWN_SECONDS

    @pytest.mark.parametrize("value", [0, DEFAULT_JWKS_REFRESH_COOLDOWN_SECONDS, MAX_JWKS_REFRESH_COOLDOWN_SECONDS])
    def test_preference_accepts_supported_values(self, admin_api_client, preference_manager, value):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        response = admin_api_client.put(url, {self.name: value}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert admin_api_client.get(url).data[self.name] == value

    @pytest.mark.parametrize("value", [-1, MAX_JWKS_REFRESH_COOLDOWN_SECONDS + 1])
    def test_preference_rejects_values_outside_its_bounds(self, admin_api_client, preference_manager, value):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        response = admin_api_client.put(url, {self.name: value}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestCORSPreferences:
    """Tests for the CORS preferences used by the Envoy xDS policy."""

    section = "configuration"

    @pytest.mark.parametrize(
        "name,default",
        [
            ("CORS_ALLOWED_ORIGINS", []),
            ("CORS_ALLOWED_ORIGIN_REGEXES", []),
            ("CORS_ALLOW_ALL_ORIGINS", False),
            ("CORS_ALLOW_CREDENTIALS", False),
        ],
    )
    def test_cors_preferences_are_registered(self, name, default):
        preference = gateway_preference_registry.get(name, self.section)

        assert preference.default == default

    @pytest.mark.parametrize(
        "name,value",
        [
            ("CORS_ALLOWED_ORIGINS", ["https://app.example.com"]),
            ("CORS_ALLOWED_ORIGIN_REGEXES", [r"^https://app\.example\.com$"]),
            ("CORS_ALLOW_ALL_ORIGINS", True),
            ("CORS_ALLOW_CREDENTIALS", True),
        ],
    )
    def test_cors_preferences_accept_values(self, admin_api_client, preference_manager, name, value):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        response = admin_api_client.put(url, {name: value}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.data[name] == value

    @pytest.mark.parametrize(
        "name,value",
        [
            ("CORS_ALLOWED_ORIGINS", ["localhost"]),
            ("CORS_ALLOWED_ORIGIN_REGEXES", ["(?=https://app.example.com)"]),
        ],
    )
    def test_cors_preferences_reject_invalid_values(self, admin_api_client, preference_manager, name, value):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        response = admin_api_client.put(url, {name: value}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_cors_list_settings_are_not_persisted_as_preference_values(self, admin_api_client, preference_manager):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        with override_settings(CORS_ALLOWED_ORIGINS=["https://settings.example.com"]):
            response = admin_api_client.put(url, {"CORS_ALLOWED_ORIGINS": ["https://pref.example.com"]}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert set(response.data["CORS_ALLOWED_ORIGINS"]) == {"https://settings.example.com", "https://pref.example.com"}
        stored = Preference.objects.get(section=self.section, name="CORS_ALLOWED_ORIGINS")
        assert json.loads(stored.raw_value) == ["https://pref.example.com"]

    def test_cors_list_preference_preserves_order(self, admin_api_client, preference_manager):
        from django.core.cache import cache

        cache.delete(gateway_preference_registry.manager().get_cache_key(self.section, "CORS_ALLOWED_ORIGINS"))
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})
        origins = ["https://z.example.com", "https://a.example.com"]

        response = admin_api_client.put(url, {"CORS_ALLOWED_ORIGINS": origins}, format="json")

        assert response.status_code == status.HTTP_200_OK
        stored = Preference.objects.get(section=self.section, name="CORS_ALLOWED_ORIGINS")
        assert json.loads(stored.raw_value) == origins

    def test_cors_boolean_settings_override_ui_value(self, admin_api_client, preference_manager):
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        with override_settings(CORS_ALLOW_ALL_ORIGINS=True):
            response = admin_api_client.put(url, {"CORS_ALLOW_ALL_ORIGINS": False}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["CORS_ALLOW_ALL_ORIGINS"] is True
        stored = Preference.objects.get(section=self.section, name="CORS_ALLOW_ALL_ORIGINS")
        assert stored.raw_value == "False"

    @pytest.mark.parametrize(
        "name,value",
        [
            ("CORS_ALLOWED_ORIGINS", ["https://app.example.com"]),
            ("CORS_ALLOWED_ORIGIN_REGEXES", [r"^https://app\.example\.com$"]),
            ("CORS_ALLOW_ALL_ORIGINS", True),
            ("CORS_ALLOW_CREDENTIALS", True),
        ],
    )
    def test_cors_preference_change_clears_lds_cache(
        self,
        admin_api_client,
        preference_manager,
        django_capture_on_commit_callbacks,
        name,
        value,
    ):
        from django.core.cache import cache

        from aap_gateway_api.preferences import gateway_preference_registry
        from aap_gateway_api.views.api.envoy.rest_control_plane import XDS_CACHE_KEY_LDS

        # Earlier API tests may leave the shared preference cache populated even
        # though the test database transaction was rolled back.
        cache.delete(gateway_preference_registry.manager().get_cache_key(self.section, name))
        cache.set(XDS_CACHE_KEY_LDS, {"listeners": []})
        url = get_relative_url("setting-section-list", kwargs={"category_slug": self.section})

        with django_capture_on_commit_callbacks(execute=True):
            response = admin_api_client.put(url, {name: value}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert cache.get(XDS_CACHE_KEY_LDS) is None
