import logging

import pytest
from ansible_base.lib.utils.settings import SettingNotSetException
from django.core.cache import cache
from django.test import override_settings

from aap_gateway_api.utils.cors import (
    _as_bool,
    _as_list,
    _get_effective_setting,
    _origin_matcher,
    _wildcard_origin_to_regex,
    build_cors_policy,
    invalidate_cors_xds_cache,
)
from aap_gateway_api.utils.requests import check_cors_origin, check_cors_regex, check_csrf_origin
from aap_gateway_api.views.api.envoy.rest_control_plane import XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2

CORS_PREFERENCE_NAMES = (
    "CORS_ALLOWED_ORIGINS",
    "CORS_ALLOWED_ORIGIN_REGEXES",
    "CORS_ALLOW_ALL_ORIGINS",
    "CORS_ALLOW_CREDENTIALS",
)


@pytest.fixture(autouse=True)
def _clear_cors_preference_cache():
    """Drop cached preference values other tests may have left behind.

    build_cors_policy() reads the dynamic preference value, which is cached in
    the shared cache backend. Another test can leave, for example,
    CORS_ALLOW_ALL_ORIGINS=True cached even though its database row was rolled
    back, so clear these entries around every test in this module.
    """
    from aap_gateway_api.preferences import gateway_preference_registry

    manager = gateway_preference_registry.manager()
    cache_keys = [manager.get_cache_key("configuration", name) for name in CORS_PREFERENCE_NAMES]
    cache.delete_many(cache_keys)
    yield
    cache.delete_many(cache_keys)


def _safe_regex(pattern):
    return {"safe_regex": {"regex": pattern, "google_re2": {"max_program_size": 10000}}}


@pytest.mark.parametrize(
    "origin,expected_error",
    [
        ("https://app.example.com", None),
        ("https://app.example.com/", None),
        ("https://*.example.com", None),
        ("*", None),
        ("http://localhost:8000", None),
        ("https://[::1]:8443", None),
        ("localhost", "The origin must start with either http:// or https://"),
        ("https://app.example.com/api/", "The origin must include only the scheme and hostname"),
        ("https://user:pass@app.example.com", "The origin must not include user information"),
        ("https://app.example.com:not-a-port", "Unable to parse this as a URL"),
    ],
)
def test_check_cors_origin(origin, expected_error):
    error = check_cors_origin(origin)

    if expected_error is None:
        assert error is None
    else:
        assert expected_error in error


@pytest.mark.parametrize(
    "regex,expected_error",
    [
        (r"^https://app\.example\.com$", None),
        (r"http://localhost/*", None),
        (r"\++", None),
        (r"\\1", None),
        ("", "must not be empty"),
        ("(", "Invalid regular expression"),
        ("(?=https://app.example.com)", "lookahead assertions are not supported"),
        ("(?x)https://app\\.example\\.com", "Unsupported inline regular expression flags"),
        ("(?a)https://app\\.example\\.com", "Unsupported inline regular expression flags"),
        ("(?U)https://app\\.example\\.com", "Unsupported inline regular expression flags"),
        (r"^(a)?(?(1)b|c)$", "conditional groups are not supported"),
        (r"^https://(app)\.example\.com$\1", "Backreferences are not supported"),
        ("a{1001}", "Repetition counts above 1000"),
        ("a{1,1001}", "Repetition counts above 1000"),
        (r"(a{100}){20}", "Nested repetition counts above 1000"),
        (r"(abcdefghijklmnopqrst){1000}", "expands to more than 10000"),
        (r"[a{1001}]", None),
        (r"(a|b){1000}", None),
        ("x" * 1025, "characters or fewer"),
        (r"(a)*", None),
        ("a*+", "Possessive quantifiers are not supported"),
        ("a{1,2}+", "Possessive quantifiers are not supported"),
        (123, "Expected string type"),
        ("a\tb", "control characters"),
        ("a{b}", None),
        ("[?+]", None),
        ("[*+]", None),
        ("[[:alpha:]]", "POSIX character classes are not supported"),
        (r"https://app\\u\.example\.com", None),
        (r"[\b]", "\\b is not supported inside a character class"),
        (r"\bword\b", None),
        ("(" * 500 + ")" * 500, "Invalid regular expression"),
        (r"[^a]{1000}", "expands to more than 10000"),
        (r"[^a]{100}", None),
        (r"[^a]{1000}[^b]{1000}\D{1000}", "expands to more than 10000"),
        (f"(?:[{''.join(chr(0x100 + i) for i in range(500))}]{{999}})", "expands to more than 10000"),
    ],
)
def test_check_cors_regex(regex, expected_error):
    error = check_cors_regex(regex)

    if expected_error is None:
        assert error is None
    else:
        assert expected_error in error


@pytest.mark.django_db
def test_build_cors_policy_is_disabled_by_default():
    with override_settings(CORS_ALLOWED_ORIGINS=[], CORS_ALLOWED_ORIGIN_REGEXES=[], CORS_ALLOW_ALL_ORIGINS=False):
        assert build_cors_policy() is None


@pytest.mark.django_db
def test_build_cors_policy_exact_origin():
    with override_settings(CORS_ALLOWED_ORIGINS=["https://App.Example.com/"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "https://app.example.com"}]
    assert policy["allow_methods"] == "*"
    assert policy["allow_headers"] == "*"
    assert policy["forward_not_matching_preflights"] is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "origin,expected",
    [
        ("https://App.Example.com:443/", "https://app.example.com"),
        ("http://App.Example.com:80/", "http://app.example.com"),
        ("https://App.Example.com:8443/", "https://app.example.com:8443"),
    ],
)
def test_build_cors_policy_normalizes_default_ports(origin, expected):
    with override_settings(CORS_ALLOWED_ORIGINS=[origin]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": expected}]


@pytest.mark.django_db
def test_build_cors_policy_wildcard_origin():
    with override_settings(CORS_ALLOWED_ORIGINS=["https://*.Example.com"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [_safe_regex(r"^https://(?:[^.]+\.)+example\.com$")]


@pytest.mark.django_db
def test_build_cors_policy_regex_uses_awx_prefix_semantics():
    with override_settings(CORS_ALLOWED_ORIGIN_REGEXES=[r"http://localhost/*"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [_safe_regex(r"^(?:http://localhost/*).*$")]


@pytest.mark.django_db
def test_build_cors_policy_allow_all_wins_and_sets_credentials():
    with override_settings(
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        CORS_ALLOW_ALL_ORIGINS=True,
        CORS_ALLOW_CREDENTIALS=True,
    ):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "*"}]
    assert policy["allow_credentials"] is True


@pytest.mark.django_db
def test_build_cors_policy_skips_invalid_entries(caplog):
    with override_settings(CORS_ALLOWED_ORIGINS=["not-an-origin", "https://app.example.com"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "https://app.example.com"}]
    assert "CORS_ALLOWED_ORIGINS has an invalid value" in caplog.text


@pytest.mark.django_db
def test_build_cors_policy_uses_preference_value(preference_manager):
    with preference_manager.set("configuration", "CORS_ALLOWED_ORIGINS", ["https://pref.example.com"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "https://pref.example.com"}]


def test_build_cors_policy_filters_before_capping(monkeypatch):
    values = {
        "CORS_ALLOWED_ORIGINS": ["not-an-origin"] * 100 + ["https://valid.example.com"],
        "CORS_ALLOWED_ORIGIN_REGEXES": [],
        "CORS_ALLOW_ALL_ORIGINS": False,
        "CORS_ALLOW_CREDENTIALS": False,
    }
    monkeypatch.setattr("aap_gateway_api.utils.cors._get_effective_setting", lambda name, default, failures=None: values.get(name, default))

    policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "https://valid.example.com"}]


def test_build_cors_policy_caps_valid_lists(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="aap.gateway.utils.cors")
    values = {
        "CORS_ALLOWED_ORIGINS": [f"https://host{index}.example.com" for index in range(101)],
        "CORS_ALLOWED_ORIGIN_REGEXES": [rf"^https://regex{index}\.example\.com$" for index in range(51)],
        "CORS_ALLOW_ALL_ORIGINS": False,
        "CORS_ALLOW_CREDENTIALS": False,
    }
    monkeypatch.setattr("aap_gateway_api.utils.cors._get_effective_setting", lambda name, default, failures=None: values.get(name, default))

    policy = build_cors_policy()

    matchers = policy["allow_origin_string_match"]
    assert len([matcher for matcher in matchers if "exact" in matcher]) == 100
    assert len([matcher for matcher in matchers if "safe_regex" in matcher]) == 50
    assert "using the first 100" in caplog.text
    assert "using the first 50" in caplog.text


@pytest.mark.django_db
def test_build_cors_policy_credentials_without_origins_is_disabled():
    with override_settings(CORS_ALLOWED_ORIGINS=[], CORS_ALLOWED_ORIGIN_REGEXES=[], CORS_ALLOW_CREDENTIALS=True):
        assert build_cors_policy() is None


def test_build_cors_policy_never_raises(monkeypatch, caplog):
    monkeypatch.setattr("aap_gateway_api.utils.cors._last_cors_policy", None)

    with override_settings(CORS_ALLOWED_ORIGINS=["https://stale.example.com"]):
        good_policy = build_cors_policy()

    def _raise():
        raise RuntimeError("unexpected CORS failure")

    monkeypatch.setattr("aap_gateway_api.utils.cors._build_cors_policy", _raise)

    # Reuse the last good policy rather than dropping CORS and header stripping.
    assert build_cors_policy() == good_policy
    assert "Unable to build the CORS policy" in caplog.text


@pytest.mark.django_db
def test_invalidate_cors_xds_cache(django_capture_on_commit_callbacks):
    cache.set(XDS_CACHE_KEY_LDS, {"listeners": []})
    cache.set(XDS_CACHE_KEY_LDS_V2, {"fingerprint": "stale", "data": {}})

    with django_capture_on_commit_callbacks(execute=True):
        invalidate_cors_xds_cache()

    assert cache.get(XDS_CACHE_KEY_LDS) is None
    assert cache.get(XDS_CACHE_KEY_LDS_V2) is None


def test_build_cors_policy_skips_invalid_regexes(monkeypatch, caplog):
    # Bypass preference validation so the policy builder sees the raw value.
    values = {
        "CORS_ALLOWED_ORIGINS": [],
        "CORS_ALLOWED_ORIGIN_REGEXES": ["(", r"^https://regex\.example\.com$"],
        "CORS_ALLOW_ALL_ORIGINS": False,
        "CORS_ALLOW_CREDENTIALS": False,
    }
    monkeypatch.setattr("aap_gateway_api.utils.cors._get_effective_setting", lambda name, default, failures=None: values.get(name, default))

    policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [_safe_regex(r"^(?:^https://regex\.example\.com$).*$")]
    assert "Ignoring invalid CORS_ALLOWED_ORIGIN_REGEXES value" in caplog.text


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, []),
        ('["a","b"]', ["a", "b"]),
        ("not-json", []),
        ({"a": 1}, []),
        (b"bytes", []),
        (["a", 1, "b"], ["a", "b"]),
    ],
)
def test_as_list_normalizes(value, expected):
    assert _as_list(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (" TRUE ", True),
        ("off", False),
        ("", False),
        ("maybe", False),
        (3, True),
        (0, False),
    ],
)
def test_as_bool_normalizes(value, expected):
    assert _as_bool(value) is expected


def test_get_effective_setting_falls_back_when_missing(monkeypatch):
    def _raise(name):
        raise SettingNotSetException()

    monkeypatch.setattr("aap_gateway_api.utils.cors.get_setting", _raise)

    assert _get_effective_setting("CORS_SETTING_WITHOUT_DJANGO_VALUE", ["https://fallback.example.com"]) == ["https://fallback.example.com"]


def test_get_effective_setting_falls_back_on_error(monkeypatch, caplog):
    def _raise(name):
        raise RuntimeError("preference store unavailable")

    monkeypatch.setattr("aap_gateway_api.utils.cors.get_setting", _raise)

    assert _get_effective_setting("CORS_ALLOWED_ORIGINS", []) == []
    assert "Unable to read CORS preference" in caplog.text


def test_wildcard_origin_to_regex_keeps_explicit_port():
    assert _wildcard_origin_to_regex("https://*.example.com:8443") == r"^https://(?:[^.]+\.)+example\.com:8443$"


def test_origin_matcher_accepts_literal_star():
    assert _origin_matcher("*") == {"exact": "*"}


def test_check_csrf_origin_rejects_unparseable_port():
    assert "Unable to parse this as a URL" in check_csrf_origin("http://[::1")


def test_build_cors_policy_dedupes_equivalent_origins():
    with override_settings(CORS_ALLOWED_ORIGINS=["https://App.Example.com/", "https://app.example.com"]):
        policy = build_cors_policy()

    assert policy["allow_origin_string_match"] == [{"exact": "https://app.example.com"}]


def test_as_list_logs_dropped_non_string_entries(caplog):
    caplog.set_level(logging.WARNING, logger="aap.gateway.utils.cors")
    assert _as_list(["https://a.example.com", 42, None]) == ["https://a.example.com"]
    assert "Ignoring non-string entries" in caplog.text


def test_build_cors_policy_keeps_last_policy_when_settings_read_fails(monkeypatch):
    monkeypatch.setattr("aap_gateway_api.utils.cors._last_cors_policy", None)

    with override_settings(CORS_ALLOWED_ORIGINS=["https://good.example.com"]):
        good_policy = build_cors_policy()

    def _raise(name, default, failures=None):
        if failures is not None:
            failures.append(name)
        return default

    monkeypatch.setattr("aap_gateway_api.utils.cors._get_effective_setting", _raise)

    assert build_cors_policy() == good_policy
    assert build_cors_policy() == good_policy
