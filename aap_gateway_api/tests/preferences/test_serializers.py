import pytest
from dynamic_preferences.serializers import SerializationError

from aap_gateway_api.preferences.serializers import JSONSerializer, _setting_bool, _setting_list


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, []),
        ('["https://a.example.com"]', ["https://a.example.com"]),
        ("not-json", []),
        ({"a": 1}, []),
        (("a", "b"), ["a", "b"]),
        ("https://scalar.example.com", []),
    ],
)
def test_setting_list_normalizes_settings_values(value, expected):
    assert _setting_list(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (" TRUE ", True),
        ("no", False),
        ("", False),
        ("sometimes", False),
        (1, True),
        (0, False),
    ],
)
def test_setting_bool_normalizes_settings_values(value, expected):
    assert _setting_bool(value) is expected


def test_json_serializer_wraps_bare_strings():
    value = JSONSerializer.to_python("plain-value")

    assert value == "plain-value"
    assert value.is_json_string is True


@pytest.mark.parametrize("value", ['a"b', "a\nb"])
def test_json_serializer_rejects_unparseable_value(value):
    with pytest.raises(SerializationError):
        JSONSerializer.to_python(value)


def test_json_serializer_rejects_unserializable_db_value():
    with pytest.raises(SerializationError):
        JSONSerializer.to_db(object())


def test_list_save_parsing_skips_settings_union():
    from django.test import override_settings

    from aap_gateway_api.preferences.serializers import CORSOriginsSerializer

    with override_settings(CORS_ALLOWED_ORIGINS=["https://settings.example.com"]):
        parsed = CORSOriginsSerializer.to_python_for_save('["https://submitted.example.com"]')
        merged = CORSOriginsSerializer.to_python('["https://submitted.example.com"]')

    assert parsed == ["https://submitted.example.com"]
    assert "https://settings.example.com" in merged


def test_cors_origins_save_validates_submitted_list_only():
    from django.test import override_settings

    from aap_gateway_api.preferences import gateway_preference_registry
    from aap_gateway_api.preferences.serializers import CORSOriginsSerializer

    preference = gateway_preference_registry.get("CORS_ALLOWED_ORIGINS", "configuration")
    settings_origins = [f"https://s{index}.example.com" for index in range(100)]

    with override_settings(CORS_ALLOWED_ORIGINS=settings_origins):
        parsed = CORSOriginsSerializer.to_python_for_save('["https://submitted.example.com"]')

    # The settings list is already at the cap; the submitted list is not.
    preference.validate(parsed)


def test_list_save_ignores_non_string_settings_entries():
    from django.test import override_settings

    from aap_gateway_api.preferences.serializers import CORSOriginsSerializer

    with override_settings(CORS_ALLOWED_ORIGINS=["https://a.example.com", {}]):
        stored = CORSOriginsSerializer.to_db(["https://submitted.example.com"])

    assert "https://submitted.example.com" in stored
