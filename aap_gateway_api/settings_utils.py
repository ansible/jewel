import json
import logging
import os
import sys

from ansible_base.lib.dynamic_config import load_python_file_with_injected_context
from ansible_base.lib.utils.validation import to_python_boolean
from dynaconf import Dynaconf, Validator

logger = logging.getLogger('aap.gateway.settings.utils')
_GATEWAY_ETC_DIRECTORY = '/etc/ansible-automation-platform/gateway/'
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_TLS_PROTOCOL_VERSIONS = ('TLSv1_2', 'TLSv1_3')

# Dynaconf converts only a subset of boolean spellings (true/false and
# True/False) from environment variables. Others such as "FALSE", "No", or "1"
# stay strings or integers, and a truthy value would silently enable the
# setting. Validate the type so unsupported values fail loudly.
DYNACONF_VALIDATORS = [
    Validator("API_ROOTS_REQUIRE_AUTHENTICATION", is_type_of=bool),
    Validator("GATEWAY_TLS_MINIMUM_PROTOCOL_VERSION", is_type_of=str, is_in=_TLS_PROTOCOL_VERSIONS),
    Validator("GATEWAY_TLS_MAXIMUM_PROTOCOL_VERSION", is_type_of=str, is_in=_TLS_PROTOCOL_VERSIONS),
    Validator(
        "GATEWAY_TLS_MAXIMUM_PROTOCOL_VERSION",
        condition=lambda value: value != "TLSv1_2",
        when=Validator("GATEWAY_TLS_MINIMUM_PROTOCOL_VERSION", condition=lambda value: value == "TLSv1_3"),
    ),
]


# Mapping of environment variables to Dynaconf settings keys.
# Each entry is (env_var_name, setting_key) or (env_var_name, setting_key, transform).
_CUSTOM_ENVVAR_MAPPINGS = (
    ("DATABASE_ENGINE", "DATABASES__default__ENGINE"),
    ("DATABASE_NAME", "DATABASES__default__NAME"),
    ("DATABASE_USER", "DATABASES__default__USER"),
    ("DATABASE_PASSWORD", "DATABASES__default__PASSWORD"),
    ("DATABASE_HOST", "DATABASES__default__HOST"),
    ("DATABASE_PORT", "DATABASES__default__PORT"),
    ("DATABASE_OPTIONS", "DATABASES__default__OPTIONS", json.loads),
    ("ENVOY_HOSTNAME", "ENVOY_HOSTNAME"),
    ("ENVOY_VERIFY_HTTPS_CERTIFICATES", "ENVOY_VERIFY_HTTPS_CERTIFICATES"),
    ("ENVOY_PER_CONNECTION_BUFFER_LIMIT_BYTES", "ENVOY_PER_CONNECTION_BUFFER_LIMIT_BYTES"),
    ("GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH", "GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH"),
    ("GATEWAY_CERT_FILE", "GATEWAY_CERT_FILE"),
    ("GATEWAY_KEY_FILE", "GATEWAY_KEY_FILE"),
    ("GATEWAY_PATH_REWRITE_SCRIPT_FILE", "GATEWAY_PATH_REWRITE_SCRIPT_FILE"),
    ("REDIS_URL", "CACHES__primary__LOCATION"),
    ("CACHE_KEY_PREFIX", "CACHES__primary__KEY_PREFIX"),
    ("REDIS_TLS", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__ssl", to_python_boolean),
    ("REDIS_MODE", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__mode"),
    ("REDIS_SSL_CERT_REQS", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__ssl_cert_reqs"),
    ("REDIS_HOSTS", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__redis_hosts"),
    ("REDIS_KEY_FILE", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__ssl_keyfile"),
    ("REDIS_CERT_FILE", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__ssl_certfile"),
    ("REDIS_CA_CERT_FILE", "CACHES__primary__OPTIONS__CLIENT_CLASS_KWARGS__ssl_ca_certs"),
    ("FALLBACK_CACHE_FILE", "CACHES__fallback__LOCATION"),
    ("CSRF_TRUSTED_ORIGINS", "CSRF_TRUSTED_ORIGINS"),
    ("LOGOUT_ALLOWED_HOSTS", "LOGOUT_ALLOWED_HOSTS", lambda v: v.split(",")),
    ("PING_PAGE_CHECK_TIMEOUT", "PING_PAGE_CHECK_TIMEOUT"),
    ("PING_PAGE_CHECK_IGNORE_CERT", "PING_PAGE_CHECK_IGNORE_CERT", to_python_boolean),
)


def load_custom_envvars(settings):
    """Set settings from custom environment variables that are unprefixed.

    This function uses Dynaconf merging syntax.
    """
    data = {}

    for entry in _CUSTOM_ENVVAR_MAPPINGS:
        env_var, setting_key = entry[0], entry[1]
        transform = entry[2] if len(entry) > 2 else None
        value = os.getenv(env_var)
        if value is not None:
            data[setting_key] = transform(value) if transform else value

    # override invalid settings
    if settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH < settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE:
        sys.stderr.write(
            f"GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH was set lower than allowed minimum ({settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE}),"
            f" setting to {settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE}\n"
        )
        data["GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH"] = settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH_MIN_VALUE

    has_database_options = "DATABASES__default__OPTIONS" in data
    database_options = data.pop("DATABASES__default__OPTIONS", None)

    settings.update(data, loader_identifier="settings:load_custom_envvars", merge=True)
    if has_database_options:
        settings.set(
            "DATABASES__default__OPTIONS",
            database_options,
            loader_identifier="settings:load_custom_envvars",
            merge=False,
        )


def set_secret_key(settings):
    """Based on the value of GATEWAY_SECRET_KEY_FILE, set the SECRET_KEY setting."""

    settings.setdefault("SECRET_KEY_FILE", f'{_GATEWAY_ETC_DIRECTORY}/SECRET_KEY')

    # Make this unique, and don't share it with anybody.
    try:
        with open(settings.SECRET_KEY_FILE, 'rb') as f:
            settings.set("SECRET_KEY", f.read().strip(), loader_identifier="settings:set_secret_key")
    except FileNotFoundError:
        raise ImportError(f"Missing secret file {settings.SECRET_KEY_FILE}")
    except PermissionError:
        raise ImportError(f"Unable to read {settings.SECRET_KEY_FILE}")
    except Exception as e:
        raise ImportError(f"Unhandled exception when reading {settings.SECRET_KEY_FILE}, ({e.__class__}): {e}")


def load_grpc_settings(settings: Dynaconf) -> None:
    from sys import argv

    if 'start_grpc_server' not in argv:
        logger.debug('Not starting GRPC server, skipped loading GRPC settings')
        return

    logger.debug('Loading GRPC settings')

    settings.load_file("grpc_defaults.py")

    # Load settings for the GRPC server
    settings_file_path = os.environ.get('GATEWAY_GRPC_SETTINGS_FILE', f'{_GATEWAY_ETC_DIRECTORY}/grpc_settings.py')
    load_python_file_with_injected_context(settings_file_path, settings=settings)


def apply_grpc_database_options(settings: Dynaconf) -> None:
    """Apply the gRPC server's backend-specific database OPTIONS.

    grpc_defaults.py defines ``GRPC_DATABASE_OPTIONS`` keyed by database
    engine. This runs after every settings source that can select the engine
    (standard YAML files, environment variables) has loaded, resolves the
    final engine, and merges that engine's defaults into the default
    database's OPTIONS — explicit configuration always takes precedence, so
    only keys not already set are filled in. Engines without an entry get no
    backend-specific defaults. Only acts on gRPC server startup, so other
    processes are untouched.
    """
    from sys import argv

    if 'start_grpc_server' not in argv:
        return

    default_db = settings.DATABASES.get("default", {})
    # The engine in settings is final here — every source that can select it
    # has already loaded. Deliberately do NOT consult the DATABASE_ENGINE
    # environment variable: it may be stale or divergent from the configured
    # engine, and a stale value would merge PostgreSQL options into an ODBC
    # OPTIONS dict (or vice versa).
    database_engine = default_db.get("ENGINE")
    backend_defaults = dict(settings.GRPC_DATABASE_OPTIONS.get(database_engine, {}))
    if not backend_defaults:
        return

    options = dict(default_db.get("OPTIONS") or {})
    for key, value in backend_defaults.items():
        options.setdefault(key, value)
    settings.set("DATABASES__default__OPTIONS", options, loader_identifier="settings:grpc_database_options", merge=False)


def load_healthcheck_settings(settings: Dynaconf) -> None:
    """Create a 'healthcheck' DATABASES alias derived from 'default'.

    Deep-copies the full default DB config via ``to_dict()`` so every key
    (including any installer-added ones) is preserved, then overlays the
    backend-specific timeout so PingView._check_db() fails fast instead of
    blocking for ~130 s on unreachable hosts.
    """
    default_db = settings.DATABASES.get("default")
    if not default_db:
        return
    healthcheck_db = default_db.to_dict()
    if default_db.get("ENGINE") == "ansible_base.backends.mssql":
        # connection_timeout is per attempt; mssql-django would otherwise retry
        # 5 times with a 5 s backoff, keeping the ping slow on dead hosts.
        healthcheck_db.setdefault("OPTIONS", {}).update(connection_timeout=3, connection_retries=0)
    else:
        healthcheck_db.setdefault("OPTIONS", {})["connect_timeout"] = 3
    healthcheck_db["CONN_MAX_AGE"] = 0
    healthcheck_db["CONN_HEALTH_CHECKS"] = True
    healthcheck_db["TEST"] = {"MIRROR": "default"}
    settings.set("DATABASES__healthcheck", healthcheck_db)


def load_oidc_provider_settings(settings: Dynaconf) -> None:
    """Load OIDC provider settings.

    Loads OAuth2/OIDC provider configuration from oidc_provider.py,
    enabling Gateway to act as an OIDC Provider for authentication.
    """
    logger.debug('Loading OIDC provider settings')

    settings.load_file(os.path.join(_MODULE_DIR, "oidc_provider.py"))

    # Set OIDC issuer endpoint to FRONT_END_URL + /o
    # This ensures the issuer in OIDC discovery metadata is consistent regardless of
    # the Host header in the request, and matches the issuer used in workload identity tokens.
    front_end_url = settings.get('FRONT_END_URL', '')
    if front_end_url:
        settings.set('OAUTH2_PROVIDER__OIDC_ISS_ENDPOINT', f'{front_end_url}/o')
