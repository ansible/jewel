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
