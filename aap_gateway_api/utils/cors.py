import json
import logging
import re
from collections.abc import Iterable
from typing import Any, Optional
from urllib.parse import urlparse

from ansible_base.lib.utils.settings import SettingNotSetException
from django.conf import settings
from django.db import transaction

from aap_gateway_api.utils.preferences import get_setting
from aap_gateway_api.utils.requests import CORS_MAX_ORIGIN_REGEXES, CORS_MAX_ORIGINS, CORS_RE2_MAX_PROGRAM_SIZE, check_cors_origin, check_cors_regex

logger = logging.getLogger("aap.gateway.utils.cors")

CORS_PREFLIGHT_MAX_AGE = "600"
# Envoy's CORS filter echoes the requested method and headers when these are
# set to "*", including for credentialed preflights. The browser receives
# concrete values, not a literal wildcard.
CORS_ALLOW_METHODS = "*"
CORS_ALLOW_HEADERS = "*"


def _get_effective_setting(name: str, default: Any, failures: Optional[list] = None) -> Any:
    """Read a preference, falling back to the Django setting.

    CORS is built while serving an xDS request. A corrupt preference, an
    unavailable database, or a missing registration must not prevent Envoy
    from receiving its listener configuration.
    """
    try:
        return get_setting(name)
    except SettingNotSetException:
        return getattr(settings, name, default)
    except Exception:
        logger.exception("Unable to read CORS preference %s; falling back to Django settings", name)
        if failures is not None:
            failures.append(name)
        return getattr(settings, name, default)


# These helpers intentionally duplicate the ones in preferences/serializers.py:
# the xDS path must keep working when the preference layer is unavailable, and
# this variant filters non-string entries instead of preserving them so the
# settings API can raise its normal bad-type validation error.
def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            logger.error("Expected a list for a CORS setting, got %r", value)
            return []
    if not isinstance(value, Iterable) or isinstance(value, (bytes, bytearray, dict)):
        logger.error("Expected a list for a CORS setting, got %r", value)
        return []
    items = [item for item in value if isinstance(item, str)]
    if len(items) != len(list(value)):
        logger.warning("Ignoring non-string entries in a CORS setting: %r", list(value))
    return items


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"", "0", "false", "no", "off"}:
            return False
        logger.error("Expected a boolean for a CORS setting, got %r", value)
        return False
    return bool(value)


def _normalize_origin(value: str) -> str:
    """Return the scheme and host in the form browsers put in Origin."""
    parts = urlparse(value.strip())
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if (scheme == "https" and parts.port == 443) or (scheme == "http" and parts.port == 80):
        netloc = netloc.rsplit(":", 1)[0]
    return f"{scheme}://{netloc}"


def _wildcard_origin_to_regex(value: str) -> str:
    parts = urlparse(value.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    host_pattern = re.escape(hostname).replace(r"\*\.", r"(?:[^.]+\.)+")
    port = ""
    if parts.port and not ((scheme == "https" and parts.port == 443) or (scheme == "http" and parts.port == 80)):
        port = f":{parts.port}"
    return f"^{re.escape(scheme)}://{host_pattern}{re.escape(port)}$"


def _origin_matcher(value: str) -> dict:
    if value == "*":
        # Envoy's CORS filter treats a matcher matching the literal "*" as
        # allow-all (CorsFilter::isOriginAllowed checks match("*")).
        return {"exact": "*"}
    if "*" in value:
        return _safe_regex_matcher(_wildcard_origin_to_regex(value))
    return {"exact": _normalize_origin(value)}


def _safe_regex_matcher(value: str) -> dict:
    # Envoy defaults the RE2 error threshold to 100 instructions. The
    # validator estimates the compiled size and rejects anything above
    # CORS_RE2_MAX_PROGRAM_SIZE, so raise the matcher limit to the same value
    # instead of failing valid origin patterns that exceed the default.
    return {"safe_regex": {"regex": value, "google_re2": {"max_program_size": CORS_RE2_MAX_PROGRAM_SIZE}}}


def _regex_matcher(value: str) -> dict:
    # django-cors-headers uses re.match(), which is a prefix match. Keep the
    # same semantics so existing AWX/AAP 2.4 regexes continue to behave the
    # same way. Envoy's StringMatcher is written as an explicit whole-string
    # match so the generated RE2 expression is unambiguous.
    return _safe_regex_matcher(f"^(?:{value}).*$")


def _dedupe_matchers(matchers: list[dict]) -> list[dict]:
    seen = set()
    unique = []
    for matcher in matchers:
        key = json.dumps(matcher, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        unique.append(matcher)
    return unique


_last_cors_policy: Optional[dict] = None


def build_cors_policy() -> Optional[dict]:
    """Build the Envoy CorsPolicy for the current Gateway configuration.

    Returns None when CORS has not been configured. Invalid individual entries
    are skipped and logged so one bad value cannot break the xDS listener.

    An unexpected failure keeps serving the last policy that built
    successfully. Returning None would also drop the upstream
    Access-Control-* header stripping, which would fail open.
    """
    global _last_cors_policy
    failures: list = []
    try:
        policy = _build_cors_policy(failures)
    except Exception:
        logger.critical("Unable to build the CORS policy; reusing the last successful policy", exc_info=True)
        return _last_cors_policy
    if policy is None and failures and _last_cors_policy is not None:
        logger.critical("CORS settings could not be read; reusing the last successful policy")
        return _last_cors_policy
    _last_cors_policy = policy
    return policy


def _valid_origin_matchers(origins: list[str]) -> list[dict]:
    matchers = []
    for origin in origins:
        error = check_cors_origin(origin)
        if error:
            logger.error("Ignoring invalid CORS_ALLOWED_ORIGINS value: %s", error)
            continue
        matchers.append(_origin_matcher(origin))
    return matchers


def _valid_regex_matchers(regexes: list[str]) -> list[dict]:
    matchers = []
    for regex in regexes:
        error = check_cors_regex(regex)
        if error:
            logger.error("Ignoring invalid CORS_ALLOWED_ORIGIN_REGEXES value: %s", error)
            continue
        matchers.append(_regex_matcher(regex))
    return matchers


def _cap_matchers(matchers: list[dict], limit: int, description: str) -> list[dict]:
    if len(matchers) <= limit:
        return matchers
    logger.warning("CORS %s has %d valid entries; using the first %d", description, len(matchers), limit)
    return matchers[:limit]


def _build_cors_policy(failures: Optional[list] = None) -> Optional[dict]:
    origins = _as_list(_get_effective_setting("CORS_ALLOWED_ORIGINS", [], failures))
    regexes = _as_list(_get_effective_setting("CORS_ALLOWED_ORIGIN_REGEXES", [], failures))
    allow_all = _as_bool(_get_effective_setting("CORS_ALLOW_ALL_ORIGINS", False, failures)) or "*" in origins
    allow_credentials = _as_bool(_get_effective_setting("CORS_ALLOW_CREDENTIALS", False, failures))

    if allow_all:
        matchers = [{"exact": "*"}]
    else:
        matchers = _cap_matchers(_valid_origin_matchers(origins), CORS_MAX_ORIGINS, "origin list")
        matchers += _cap_matchers(_valid_regex_matchers(regexes), CORS_MAX_ORIGIN_REGEXES, "origin regex list")

    if not matchers:
        return None

    return {
        "allow_origin_string_match": _dedupe_matchers(matchers),
        "allow_methods": CORS_ALLOW_METHODS,
        "allow_headers": CORS_ALLOW_HEADERS,
        "max_age": CORS_PREFLIGHT_MAX_AGE,
        "allow_credentials": allow_credentials,
        # Envoy is the single CORS enforcement point. Do not forward a
        # disallowed preflight to an upstream service that might add its own
        # CORS headers and bypass the gateway policy.
        "forward_not_matching_preflights": False,
    }


def invalidate_cors_xds_cache(*args, **kwargs) -> None:
    """Clear the cached LDS response after a CORS preference is committed."""
    from django.core.cache import cache

    def _clear_cache():
        # Lazy import avoids pulling the control plane into preference startup
        # and keeps this callback safe to register at module import time.
        from aap_gateway_api.views.api.envoy.rest_control_plane import XDS_LDS_CACHE_KEYS

        cache.delete_many(XDS_LDS_CACHE_KEYS)

    transaction.on_commit(_clear_cache)
