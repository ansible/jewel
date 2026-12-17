import sys
from os import environ
from unittest.mock import patch

import pytest
from ansible_base.lib.dynamic_config import factory, load_envvars
from dynaconf.validator import ValidationError

from aap_gateway_api.settings_utils import (
    _CUSTOM_ENVVAR_MAPPINGS,
    DYNACONF_VALIDATORS,
    apply_grpc_database_options,
    load_custom_envvars,
    load_grpc_settings,
    load_healthcheck_settings,
    load_oidc_provider_settings,
)


@pytest.mark.parametrize(
    "test_args,log_message,keepalives_count",
    [
        (["start_grpc_server"], "Loading GRPC settings", 75),
        (["not_the_grpc_server"], "Not starting GRPC server, skipped loading GRPC settings", 5),
    ],
)
def test_load_grpc_settings_displays_proper_message(test_args, log_message, keepalives_count, expected_log):
    DYNACONF = factory(
        __name__,
        "GATEWAY_TEST",
        # Options passed directly to dynaconf
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with expected_log(
        'aap_gateway_api.settings_utils.logger',
        'debug',
        log_message,
    ):
        with patch.object(sys, 'argv', test_args):
            load_grpc_settings(DYNACONF)
            apply_grpc_database_options(DYNACONF)
            assert DYNACONF.DATABASES['default']['OPTIONS'].get('keepalives_count', 5) == keepalives_count


def test_validate_grpc_settings_in_etc_aap_gw_override(tmp_path, expected_log, monkeypatch):
    expected_settings = 475

    # Create a temp grpc_settings.py and populate it with our expected value
    temp_settings = tmp_path / "grpc_settings.py"
    temp_settings.write_text(f"DATABASES__default__OPTIONS__keepalives_count={expected_settings}")
    monkeypatch.setenv("GATEWAY_GRPC_SETTINGS_FILE", str(temp_settings))

    DYNACONF = factory(
        __name__,
        "GATEWAY_TEST",
        # Options passed directly to dynaconf
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with expected_log(
        'aap_gateway_api.settings_utils.logger',
        'debug',
        'Loading GRPC settings',
    ):
        with patch.object(sys, 'argv', ['start_grpc_server']):
            load_grpc_settings(DYNACONF)
            assert DYNACONF.DATABASES['default']['OPTIONS'].get('keepalives_count', 0) == expected_settings


def test_apply_grpc_database_options_for_mssql(tmp_path, monkeypatch):
    temp_settings = tmp_path / "grpc_settings.py"
    temp_settings.write_text('DATABASES__default__OPTIONS__extra_params="TrustServerCertificate=yes"')
    monkeypatch.setenv("GATEWAY_GRPC_SETTINGS_FILE", str(temp_settings))
    monkeypatch.delenv("DATABASE_ENGINE", raising=False)

    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with patch.object(sys, 'argv', ['start_grpc_server']):
        load_grpc_settings(dynaconf_settings)
        # the engine arrives from a source loaded after the gRPC settings
        dynaconf_settings.set("DATABASES__default__ENGINE", "ansible_base.backends.mssql")
        apply_grpc_database_options(dynaconf_settings)

    options = dict(dynaconf_settings.DATABASES["default"]["OPTIONS"])
    assert "keepalives" not in options
    assert options["APP"] == "Django API"  # from tests/grpc_defaults.py sentinel
    assert options["extra_params"] == "TrustServerCertificate=yes"


def test_apply_grpc_database_options_for_postgres(monkeypatch):
    monkeypatch.delenv("DATABASE_ENGINE", raising=False)
    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with patch.object(sys, 'argv', ['start_grpc_server']):
        load_grpc_settings(dynaconf_settings)
        apply_grpc_database_options(dynaconf_settings)

    options = dict(dynaconf_settings.DATABASES["default"]["OPTIONS"])
    assert options["keepalives"] == 71  # from tests/grpc_defaults.py sentinel
    assert "APP" not in options


def test_apply_grpc_database_options_ignores_stale_database_engine_env(monkeypatch):
    """A stale DATABASE_ENGINE env var must not override the configured engine."""
    monkeypatch.setenv("DATABASE_ENGINE", "django.db.backends.postgresql")
    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with patch.object(sys, 'argv', ['start_grpc_server']):
        load_grpc_settings(dynaconf_settings)
        dynaconf_settings.set("DATABASES__default__ENGINE", "ansible_base.backends.mssql")
        apply_grpc_database_options(dynaconf_settings)

    options = dict(dynaconf_settings.DATABASES["default"]["OPTIONS"])
    assert options["APP"] == "Django API"  # mssql defaults, not PostgreSQL keepalives
    assert "keepalives" not in options


def test_apply_grpc_database_options_preserves_explicit_configuration(monkeypatch):
    """Explicitly configured OPTIONS win over the backend defaults."""
    monkeypatch.delenv("DATABASE_ENGINE", raising=False)
    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )

    with patch.object(sys, 'argv', ['start_grpc_server']):
        load_grpc_settings(dynaconf_settings)
        options = dict(dynaconf_settings.DATABASES["default"]["OPTIONS"])
        options["keepalives"] = 9
        dynaconf_settings.set("DATABASES__default__OPTIONS", options, merge=False)
        apply_grpc_database_options(dynaconf_settings)

    options = dict(dynaconf_settings.DATABASES["default"]["OPTIONS"])
    assert options["keepalives"] == 9
    assert options["keepalives_idle"] == 75  # unset keys still get defaults


def test_load_healthcheck_settings_uses_connection_timeout_for_mssql():
    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )
    dynaconf_settings.set(
        "DATABASES",
        {
            "default": {
                "ENGINE": "ansible_base.backends.mssql",
                "HOST": "mssql",
                "PORT": 1433,
                "NAME": "gateway",
                "USER": "sa",
                "PASSWORD": "local-test-password",
                "OPTIONS": {"driver": "ODBC Driver 18 for SQL Server"},
            }
        },
    )

    load_healthcheck_settings(dynaconf_settings)

    options = dynaconf_settings.DATABASES["healthcheck"]["OPTIONS"]
    assert options["connection_timeout"] == 3
    assert options["connection_retries"] == 0
    assert "connect_timeout" not in options


def test_load_healthcheck_settings_keeps_connect_timeout_for_postgres():
    dynaconf_settings = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )

    load_healthcheck_settings(dynaconf_settings)

    options = dynaconf_settings.DATABASES["healthcheck"]["OPTIONS"]
    assert options["connect_timeout"] == 3
    assert "connection_timeout" not in options


def test_mssql_settings_keep_cache_auto_invalidation():
    settings_with_mssql = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )
    settings_with_mssql.set("ANSIBLE_BASE_REDIS_AUTO_INVALIDATE", True)

    with patch.dict(environ, {"DATABASE_ENGINE": "ansible_base.backends.mssql"}, clear=False):
        load_custom_envvars(settings_with_mssql)

    assert settings_with_mssql.ANSIBLE_BASE_REDIS_AUTO_INVALIDATE is True


def test_load_custom_envvars_database_options():
    settings_with_options = factory(
        __name__,
        "GATEWAY_TEST",
        settings_files=["defaults.py", "settings_dev.py"],
    )
    default_options = dict(settings_with_options.DATABASES["default"]["OPTIONS"])

    with patch.dict(environ, {}, clear=False):
        environ.pop("DATABASE_OPTIONS", None)
        load_custom_envvars(settings_with_options)
    assert dict(settings_with_options.DATABASES["default"]["OPTIONS"]) == default_options

    with patch.dict(
        environ,
        {"DATABASE_OPTIONS": '{"driver": "ODBC Driver 18 for SQL Server", "extra_params": "TrustServerCertificate=yes"}'},
        clear=False,
    ):
        load_custom_envvars(settings_with_options)

    assert dict(settings_with_options.DATABASES["default"]["OPTIONS"]) == {
        "driver": "ODBC Driver 18 for SQL Server",
        "extra_params": "TrustServerCertificate=yes",
    }


def test_load_oidc_provider_settings_enabled(expected_log):
    DYNACONF = factory(
        __name__,
        "GATEWAY_TEST",
        # Options passed directly to dynaconf
        settings_files=["defaults.py", "settings_dev.py"],
    )
    DYNACONF.set('FEATURE_OIDC_WORKLOAD_IDENTITY_ENABLED', True)

    with expected_log(
        'aap_gateway_api.settings_utils.logger',
        'debug',
        'Loading OIDC provider settings',
    ):
        load_oidc_provider_settings(DYNACONF)
        assert DYNACONF.get('OAUTH2_PROVIDER').get('OIDC_ENABLED')
        # Check class name instead of isinstance() because dynaconf loads the module
        # dynamically, creating a different class object than directly imported one
        private_key = DYNACONF.get('OAUTH2_PROVIDER').get('OIDC_RSA_PRIVATE_KEY')
        assert type(private_key).__name__ == 'LazyPrivateKey'


class TestLoadCustomEnvvars:
    """Tests for load_custom_envvars and the _CUSTOM_ENVVAR_MAPPINGS table."""

    @pytest.fixture
    def dynaconf_settings(self):
        return factory(
            __name__,
            "GATEWAY_TEST",
            settings_files=["defaults.py", "settings_dev.py"],
        )

    def test_direct_passthrough_envvars(self, dynaconf_settings):
        """Test that direct passthrough env vars are mapped to the correct settings keys."""
        env_overrides = {
            "DATABASE_ENGINE": "django.db.backends.postgresql",
            "DATABASE_NAME": "testdb",
            "DATABASE_USER": "testuser",
            "DATABASE_PASSWORD": "testpass",
            "DATABASE_HOST": "db.example.com",
            "DATABASE_PORT": "5433",
            "ENVOY_HOSTNAME": "envoy.example.com",
            "GATEWAY_CERT_FILE": "/etc/ssl/cert.pem",
            "GATEWAY_KEY_FILE": "/etc/ssl/key.pem",
            "REDIS_URL": "redis://redis.example.com:6379/0",
            "CACHE_KEY_PREFIX": "test_prefix",
            "REDIS_MODE": "sentinel",
        }
        with patch.dict(environ, env_overrides, clear=False):
            load_custom_envvars(dynaconf_settings)

        assert dynaconf_settings.DATABASES["default"]["ENGINE"] == "django.db.backends.postgresql"
        assert dynaconf_settings.DATABASES["default"]["NAME"] == "testdb"
        assert dynaconf_settings.DATABASES["default"]["USER"] == "testuser"
        assert dynaconf_settings.DATABASES["default"]["PASSWORD"] == "testpass"
        assert dynaconf_settings.DATABASES["default"]["HOST"] == "db.example.com"
        assert dynaconf_settings.DATABASES["default"]["PORT"] == "5433"
        assert dynaconf_settings.ENVOY_HOSTNAME == "envoy.example.com"
        assert dynaconf_settings.GATEWAY_CERT_FILE == "/etc/ssl/cert.pem"
        assert dynaconf_settings.GATEWAY_KEY_FILE == "/etc/ssl/key.pem"
        assert dynaconf_settings.CACHES["primary"]["LOCATION"] == "redis://redis.example.com:6379/0"
        assert dynaconf_settings.CACHES["primary"]["KEY_PREFIX"] == "test_prefix"
        assert dynaconf_settings.CACHES["primary"]["OPTIONS"]["CLIENT_CLASS_KWARGS"]["mode"] == "sentinel"

    def test_boolean_transform_envvars(self, dynaconf_settings):
        """Test that boolean-transformed env vars are converted via to_python_boolean."""
        env_overrides = {
            "REDIS_TLS": "true",
            "PING_PAGE_CHECK_IGNORE_CERT": "false",
        }
        with patch.dict(environ, env_overrides, clear=False):
            load_custom_envvars(dynaconf_settings)

        assert dynaconf_settings.CACHES["primary"]["OPTIONS"]["CLIENT_CLASS_KWARGS"]["ssl"] is True
        assert dynaconf_settings.PING_PAGE_CHECK_IGNORE_CERT is False

    def test_comma_split_transform_envvar(self, dynaconf_settings):
        """Test that LOGOUT_ALLOWED_HOSTS is split on commas."""
        with patch.dict(environ, {"LOGOUT_ALLOWED_HOSTS": "host1.example.com,host2.example.com,host3.example.com"}, clear=False):
            load_custom_envvars(dynaconf_settings)

        assert dynaconf_settings.LOGOUT_ALLOWED_HOSTS == ["host1.example.com", "host2.example.com", "host3.example.com"]

    def test_unset_envvars_do_not_override_defaults(self, dynaconf_settings):
        """Test that unset env vars do not produce entries that override defaults."""
        original_hostname = dynaconf_settings.ENVOY_HOSTNAME

        # Ensure the env var is not set
        env_to_clear = [entry[0] for entry in _CUSTOM_ENVVAR_MAPPINGS]
        with patch.dict(environ, {}, clear=False):
            for var in env_to_clear:
                environ.pop(var, None)
            load_custom_envvars(dynaconf_settings)

        # ENVOY_HOSTNAME should retain its default value
        assert dynaconf_settings.ENVOY_HOSTNAME == original_hostname

    def test_grpc_min_value_override(self, dynaconf_settings):
        """Test that GRPC message length is overridden when set below minimum."""
        min_value = dynaconf_settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE
        below_min = str(min_value - 1)

        with patch.dict(environ, {"GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH": below_min}, clear=False):
            # First apply the env var so it gets set on settings
            dynaconf_settings.set("GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH", int(below_min))
            load_custom_envvars(dynaconf_settings)

        assert dynaconf_settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH == min_value

    def test_grpc_min_value_stderr_message(self, dynaconf_settings, capsys):
        """Test that a warning is written to stderr when GRPC value is below minimum."""
        min_value = dynaconf_settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE
        below_min = str(min_value - 1)

        with patch.dict(environ, {"GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH": below_min}, clear=False):
            dynaconf_settings.set("GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH", int(below_min))
            load_custom_envvars(dynaconf_settings)

        captured = capsys.readouterr()
        assert "GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH was set lower than allowed minimum" in captured.err

    def test_grpc_above_min_not_overridden(self, dynaconf_settings):
        """Test that GRPC message length is NOT overridden when at or above minimum."""
        min_value = dynaconf_settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE
        above_min = str(min_value + 100)

        with patch.dict(environ, {"GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH": above_min}, clear=False):
            dynaconf_settings.set("GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH", int(above_min))
            load_custom_envvars(dynaconf_settings)

        # The env var value is applied as a string (env vars are always strings);
        # the GRPC override does not trigger since the pre-set int value is above minimum
        assert dynaconf_settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH == above_min

    def test_fallback_cache_is_default(self, dynaconf_settings):
        """DABCacheWithFallback should be the default cache backend (works on all topologies)."""
        assert dynaconf_settings.CACHES["default"]["BACKEND"] == "ansible_base.lib.cache.fallback_cache.DABCacheWithFallback"

    def test_redis_local_cache_entry_exists(self, dynaconf_settings):
        """The sidecar Redis (Unix socket) entry should exist under the 'redis_local' key."""
        assert dynaconf_settings.CACHES["redis_local"]["BACKEND"] == "ansible_base.lib.cache.redis_cache.DABRedisCache"
        assert dynaconf_settings.CACHES["redis_local"]["LOCATION"] == "unix:///var/run/redis/redis.sock?db=4"

    def test_mapping_table_completeness(self):
        """Verify the mapping table has the expected number of entries."""
        assert len(_CUSTOM_ENVVAR_MAPPINGS) == 28

    def test_mapping_table_entry_structure(self):
        """Verify all mapping entries have valid structure (2 or 3 elements)."""
        for entry in _CUSTOM_ENVVAR_MAPPINGS:
            assert len(entry) in (2, 3), f"Entry {entry[0]} has unexpected length {len(entry)}"
            assert isinstance(entry[0], str), f"Entry {entry[0]}: env var name must be a string"
            assert isinstance(entry[1], str), f"Entry {entry[0]}: setting key must be a string"
            if len(entry) == 3:
                assert callable(entry[2]), f"Entry {entry[0]}: transform must be callable"


class TestApiRootsBoolValidation:
    """API_ROOTS_REQUIRE_AUTHENTICATION must be a real boolean, not a truthy string."""

    @pytest.fixture
    def validated_settings(self):
        return factory(
            __name__,
            "GATEWAY_TEST",
            settings_files=["defaults.py", "settings_dev.py"],
            validators=DYNACONF_VALIDATORS,
        )

    @pytest.mark.parametrize("env_value,expected", [("true", True), ("false", False)])
    def test_lowercase_boolean_envvars_are_accepted(self, validated_settings, monkeypatch, env_value, expected):
        monkeypatch.setenv("GATEWAY_TEST_API_ROOTS_REQUIRE_AUTHENTICATION", env_value)
        load_envvars(validated_settings)
        validated_settings.validators.validate()

        assert validated_settings.API_ROOTS_REQUIRE_AUTHENTICATION is expected

    @pytest.mark.parametrize("env_value", ["FALSE", "No", "0", "1", "yes", "on"])
    def test_invalid_boolean_envvars_fail_validation(self, validated_settings, monkeypatch, env_value):
        monkeypatch.setenv("GATEWAY_TEST_API_ROOTS_REQUIRE_AUTHENTICATION", env_value)
        load_envvars(validated_settings)

        with pytest.raises(ValidationError):
            validated_settings.validators.validate()


class TestTLSProtocolValidation:
    """Downstream TLS protocol bounds must be valid and ordered."""

    @pytest.fixture
    def validated_settings(self):
        return factory(
            __name__,
            "GATEWAY",
            settings_files=["defaults.py", "settings_dev.py"],
            validators=DYNACONF_VALIDATORS,
        )

    @pytest.mark.parametrize(
        "minimum,maximum",
        [
            ("TLSv1_2", "TLSv1_2"),
            ("TLSv1_2", "TLSv1_3"),
            ("TLSv1_3", "TLSv1_3"),
        ],
    )
    def test_valid_environment_protocol_bounds(self, validated_settings, monkeypatch, minimum, maximum):
        monkeypatch.setenv("GATEWAY_TLS_MINIMUM_PROTOCOL_VERSION", minimum)
        monkeypatch.setenv("GATEWAY_TLS_MAXIMUM_PROTOCOL_VERSION", maximum)
        load_envvars(validated_settings)

        assert validated_settings.TLS_MINIMUM_PROTOCOL_VERSION == minimum
        assert validated_settings.TLS_MAXIMUM_PROTOCOL_VERSION == maximum
        validated_settings.validators.validate()

    @pytest.mark.parametrize(
        "minimum,maximum",
        [
            ("TLSv1_4", "TLSv1_3"),
            ("TLSv1_2", "TLSv1_1"),
            ("TLSv1_3", "TLSv1_2"),
        ],
    )
    def test_invalid_environment_protocol_bounds(self, validated_settings, monkeypatch, minimum, maximum):
        monkeypatch.setenv("GATEWAY_TLS_MINIMUM_PROTOCOL_VERSION", minimum)
        monkeypatch.setenv("GATEWAY_TLS_MAXIMUM_PROTOCOL_VERSION", maximum)
        load_envvars(validated_settings)

        with pytest.raises(ValidationError):
            validated_settings.validators.validate()

    @pytest.mark.parametrize(
        "minimum,maximum",
        [
            ("TLSv1_2", "TLSv1_2"),
            ("TLSv1_2", "TLSv1_3"),
            ("TLSv1_3", "TLSv1_3"),
        ],
    )
    def test_valid_protocol_bounds(self, validated_settings, minimum, maximum):
        validated_settings.set("TLS_MINIMUM_PROTOCOL_VERSION", minimum)
        validated_settings.set("TLS_MAXIMUM_PROTOCOL_VERSION", maximum)

        validated_settings.validators.validate()

    @pytest.mark.parametrize(
        "minimum,maximum",
        [
            ("TLSv1_2", "TLSv1_1"),
            ("TLSv1_3", "TLSv1_2"),
            ("TLSv1_4", "TLSv1_3"),
            ("TLSv1_2", "TLSv1_4"),
        ],
    )
    def test_invalid_protocol_bounds(self, validated_settings, minimum, maximum):
        validated_settings.set("TLS_MINIMUM_PROTOCOL_VERSION", minimum)
        validated_settings.set("TLS_MAXIMUM_PROTOCOL_VERSION", maximum)

        with pytest.raises(ValidationError):
            validated_settings.validators.validate()
