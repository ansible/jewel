import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings

from aap_gateway_api.utils.preferences import get_setting


@pytest.mark.parametrize(
    "min_value,max_value",
    [
        (None, None),
        (7, None),
        (None, 7),
        (2, 87654321),
    ],
)
def test_min_max_value_of_int_range_type(min_value, max_value, register_preference, preference_manager):
    from aap_gateway_api.preferences.types import IntRangePreference

    kwargs = {}
    if min_value:
        kwargs['min_value'] = min_value
        fail_low_value = min_value - 1
        pass_low_value = min_value
    else:
        fail_low_value = IntRangePreference.DEFAULT_MIN_VALUE - 1
        pass_low_value = IntRangePreference.DEFAULT_MIN_VALUE
    if max_value:
        kwargs['max_value'] = max_value
        fail_high_value = max_value + 1
        pass_high_value = max_value
    else:
        fail_high_value = IntRangePreference.DEFAULT_MAX_VALUE + 1
        pass_high_value = IntRangePreference.DEFAULT_MAX_VALUE

    register_preference(
        section="general",
        preference_name="test_preference",
        default=7,
        required=False,
        encrypted=False,
        preference_type="int_range",
        help_text="This is a test preference",
        **kwargs,
    )

    with pytest.raises(ValidationError):
        with preference_manager.set("general", "test_preference", fail_low_value):
            pass
    with preference_manager.set("general", "test_preference", pass_low_value):
        pass  # Should not raise
    with preference_manager.set("general", "test_preference", pass_high_value):
        pass  # Should not raise
    with pytest.raises(ValidationError):
        with preference_manager.set("general", "test_preference", fail_high_value):
            pass


@pytest.mark.parametrize(
    "csrf_setting,csrf_preference_value,exception",
    [
        ([], ["https://localhost"], None),
        ([], ["localhost"], "The origin must start with either http:// or https://\\. Got: localhost"),
        ([], ["https://localhost/path"], "The origin must include only the scheme and hostname \\(no path\\)\\. Got: https://localhost/path"),
        ([], ["https://"], "The hostname should not be empty\\. Got: https://"),
        ([], "https://localhost", "Must be a list of valid origins such as"),
        ([], ["*"], None),
        ([], ["https://*.example.com"], None),
        ([], ["https://*.example.com", "https://localhost"], None),
        (["https://localhost"], ["https://*.example.com", "https://localhost"], None),
        ([], 1, "Must be a list of valid origins such as"),
    ],
)
def test_csrf_trusted_origins_type(register_preference, preference_manager, csrf_setting, csrf_preference_value, exception):
    with override_settings(CSRF_TRUSTED_ORIGINS=csrf_setting):
        register_preference(
            section="general",
            preference_name="test_preference",
            default=[],
            required=False,
            encrypted=False,
            preference_type="CSRF_list",
            help_text="This is a test preference",
        )
        if exception:
            with pytest.raises(ValidationError, match=exception):
                with preference_manager.set("general", "test_preference", csrf_preference_value):
                    pass
        else:
            with preference_manager.set("general", "test_preference", csrf_preference_value):
                pass  # Should not raise


def test_csrf_trusted_origins_changing_in_django_conf(register_preference, preference_manager):
    register_preference(
        section="general",
        preference_name="test_preference",
        default=[],
        required=False,
        encrypted=False,
        preference_type="CSRF_list",
        help_text="This is a test preference",
    )

    with override_settings(CSRF_TRUSTED_ORIGINS=["*"]):
        assert get_setting('test_preference') == ["*"], "Trusted origin should have only been *"

        with preference_manager.set('general', 'test_preference', ["https://example.com"]):
            assert get_setting('test_preference') == ["*", "https://example.com"]

    with override_settings(CSRF_TRUSTED_ORIGINS=["https://localhost"]):
        # After the preference_manager context exits, the preference should be restored to default
        # but the setting should still reflect the Django setting
        assert get_setting('test_preference') == ["https://localhost"], "Trusted origin did not update properly"


def test_csrf_invalid_value_in_settings(register_preference, expected_log):
    with override_settings(CSRF_TRUSTED_ORIGINS=[">>>"]):
        with expected_log(
            'aap_gateway_api.preferences.serializers.logger',
            'error',
            "CSRF_TRUSTED_ORIGINS has an invalid value",
        ):
            register_preference(
                section="general",
                preference_name="test_preference",
                default=[],
                required=False,
                encrypted=False,
                preference_type="CSRF_list",
                help_text="This is a test preference",
            )


@pytest.mark.parametrize("non_list_json", ['42', '"hello"', '{"key": "value"}'])
def test_csrf_serializer_non_list_value_defaults_to_empty(expected_log, non_list_json):
    """CSRFSerializer.to_python defaults to [] when the stored JSON value is not a list."""
    from aap_gateway_api.preferences.serializers import CSRFSerializer

    with override_settings(CSRF_TRUSTED_ORIGINS=[]):
        with expected_log(
            'aap_gateway_api.preferences.serializers.logger',
            'error',
            "Got a non-list value type",
        ):
            result = CSRFSerializer.to_python(non_list_json)
    assert result == []


def test_csrf_serializer_deduplicates_origin_from_settings_and_preference():
    from aap_gateway_api.preferences.serializers import CSRFSerializer

    origin = "https://example.com"
    with override_settings(CSRF_TRUSTED_ORIGINS=[origin]):
        result = CSRFSerializer.to_python('["https://example.com"]')

    assert result == [origin]


@pytest.mark.parametrize("unhashable_value", [[[]], [{}]])
def test_csrf_serializer_unhashable_value_reaches_preference_validation(register_preference, unhashable_value):
    from rest_framework.exceptions import ValidationError as DRFValidationError

    from aap_gateway_api.serializers.preferences import SettingSectionSerializer

    register_preference(
        section="general",
        preference_name="test_csrf_preference",
        default=[],
        required=False,
        encrypted=False,
        preference_type="CSRF_list",
        help_text="This is a test preference",
    )

    serializer = SettingSectionSerializer(category_slug="general")
    with pytest.raises(DRFValidationError, match="Must be a list of valid origins"):
        serializer.validate_and_save({"test_csrf_preference": unhashable_value})


@pytest.mark.parametrize(
    "value, expected_error",
    [
        ("https://example.com", None),
        ("/path/to/file", None),
        ("not_a_url", "not_a_url is not a valid URL or absolute path"),
        ("not/an/absolute/path", "not/an/absolute/path is not a valid URL or absolute path"),
        ("http://example.com", None),
        ("mailto:test@example.com", "mailto:test@example.com is not a valid URL or absolute path"),
    ],
)
def test_absolute_path_or_url_preference(register_preference, preference_manager, value, expected_error):
    register_preference(
        section="general",
        preference_name="test_preference",
        default="",
        required=False,
        encrypted=False,
        preference_type="absolute_path_or_url",
    )
    if expected_error:
        with pytest.raises(ValidationError) as e:
            with preference_manager.set("general", "test_preference", value):
                pass
        assert expected_error in str(e.value)
    else:
        with preference_manager.set("general", "test_preference", value):
            pass  # Should not raise


@pytest.mark.parametrize(
    "cors_setting,cors_preference_value,exception",
    [
        ([], ["https://app.example.com"], None),
        ([], ["https://*.example.com"], None),
        ([], ["*"], None),
        ([], ["http://localhost:8000"], None),
        (["https://settings.example.com"], ["https://pref.example.com"], None),
        ([], ["localhost"], "The origin must start with either http:// or https://"),
        ([], ["https://app.example.com/path"], "The origin must include only the scheme and hostname"),
        ([], ["https://user:pass@app.example.com"], "The origin must not include user information"),
        ([], "https://app.example.com", "Must be a list of valid origins"),
    ],
)
def test_cors_allowed_origins_type(register_preference, preference_manager, cors_setting, cors_preference_value, exception):
    with override_settings(CORS_ALLOWED_ORIGINS=cors_setting):
        register_preference(
            section="general",
            preference_name="test_cors_origins",
            default=[],
            required=False,
            encrypted=False,
            preference_type="CORS_origins",
            help_text="This is a test preference",
        )
        if exception:
            with pytest.raises(ValidationError, match=exception):
                with preference_manager.set("general", "test_cors_origins", cors_preference_value):
                    pass
        else:
            with preference_manager.set("general", "test_cors_origins", cors_preference_value):
                pass


def test_cors_origins_merge_with_django_settings(register_preference, preference_manager):
    register_preference(
        section="general",
        preference_name="test_cors_origins",
        default=[],
        required=False,
        encrypted=False,
        preference_type="CORS_origins",
        help_text="This is a test preference",
    )

    with override_settings(CORS_ALLOWED_ORIGINS=["https://settings.example.com"]):
        assert get_setting("test_cors_origins") == ["https://settings.example.com"]

        with preference_manager.set("general", "test_cors_origins", ["https://pref.example.com"]):
            assert get_setting("test_cors_origins") == ["https://settings.example.com", "https://pref.example.com"]


@pytest.mark.parametrize(
    "cors_setting,cors_preference_value,exception",
    [
        ([], [r"^https://app\.example\.com$"], None),
        ([], [r"http://localhost/*"], None),
        ([r"^https://settings\.example\.com$"], [r"^https://pref\.example\.com$"], None),
        ([], ["("], "Invalid regular expression"),
        ([], ["(?=https://app.example.com)"], "lookahead assertions are not supported"),
        ([], [r"^https://(app)\.example\.com$\\1"], "Backreferences are not supported"),
        ([], "https://app.example.com", "Must be a list of valid regular expressions"),
    ],
)
def test_cors_allowed_origin_regexes_type(register_preference, preference_manager, cors_setting, cors_preference_value, exception):
    with override_settings(CORS_ALLOWED_ORIGIN_REGEXES=cors_setting):
        register_preference(
            section="general",
            preference_name="test_cors_regexes",
            default=[],
            required=False,
            encrypted=False,
            preference_type="CORS_regex_list",
            help_text="This is a test preference",
        )
        if exception:
            with pytest.raises(ValidationError, match=exception):
                with preference_manager.set("general", "test_cors_regexes", cors_preference_value):
                    pass
        else:
            with preference_manager.set("general", "test_cors_regexes", cors_preference_value):
                pass


def test_cors_boolean_settings_are_merged(register_preference, preference_manager):
    register_preference(
        section="general",
        preference_name="test_cors_allow_all",
        default=False,
        required=False,
        encrypted=False,
        preference_type="CORS_allow_all",
        help_text="This is a test preference",
    )

    with override_settings(CORS_ALLOW_ALL_ORIGINS=True):
        assert get_setting("test_cors_allow_all") is True

        with preference_manager.set("general", "test_cors_allow_all", False):
            # The settings value remains an override when the preference is read.
            assert get_setting("test_cors_allow_all") is True


def test_cors_origins_list_limit(register_preference, preference_manager):
    register_preference(
        section="general",
        preference_name="test_cors_origins_limit",
        default=[],
        required=False,
        encrypted=False,
        preference_type="CORS_origins",
        help_text="This is a test preference",
    )
    origins = [f"https://host{index}.example.com" for index in range(101)]

    with pytest.raises(ValidationError, match="at most 100 origins"):
        with preference_manager.set("general", "test_cors_origins_limit", origins):
            pass


def test_cors_regex_list_limit(register_preference, preference_manager):
    register_preference(
        section="general",
        preference_name="test_cors_regex_limit",
        default=[],
        required=False,
        encrypted=False,
        preference_type="CORS_regex_list",
        help_text="This is a test preference",
    )
    regexes = [rf"^https://host{index}\.example\.com$" for index in range(51)]

    with pytest.raises(ValidationError, match="at most 50 regular expressions"):
        with preference_manager.set("general", "test_cors_regex_limit", regexes):
            pass
