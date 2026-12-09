import json
import logging

from django.conf import settings
from dynamic_preferences.serializers import BaseSerializer, BooleanSerializer

from aap_gateway_api.utils.requests import check_cors_origin, check_cors_regex, check_csrf_origin

logger = logging.getLogger("aap.gateway.preferences.serializers")

# Kept separate from the helpers in utils/cors.py on purpose: this variant
# preserves non-string entries so preference validation can raise its normal
# bad-type error, while the xDS path filters them and logs.


def _setting_list(value):
    """Normalize list-valued settings from Python or environment sources."""
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            logger.error("Expected a JSON list for a preference setting, got %r", value)
            return []
    if not isinstance(value, (list, tuple)):
        logger.error("Expected a list for a preference setting, got %r", value)
        return []
    return list(value)


def _setting_bool(value):
    """Normalize boolean-valued settings from Python or environment sources."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"", "0", "false", "no", "off"}:
            return False
        logger.error("Expected a boolean for a preference setting, got %r", value)
        return False
    return bool(value)


class JSONString(str):
    def __new__(cls, value):
        ret = str.__new__(cls, value)
        ret.is_json_string = True
        return ret


class JSONSerializer(BaseSerializer):
    @classmethod
    def to_python(cls, value, **kwargs):
        if value is None:
            return json.loads('null')
        try:
            ret = json.loads(value)
        except Exception:
            try:
                ret = json.loads(f'"{value}"')
            except Exception as e:
                raise cls.exception(f"Unable to convert value {value} from JSON: {e}")

        if isinstance(ret, str):
            ret = JSONString(ret)
            return ret
        return ret

    @classmethod
    def to_db(cls, value, **kwargs):
        try:
            return super().to_db(json.dumps(value), **kwargs)
        except Exception as e:
            raise cls.exception(f"Unable to convert value {value} into JSON: {e}")


class SettingsMergedListSerializer(JSONSerializer):
    setting_name = None
    setting_label = None
    validator = None

    @classmethod
    def to_python(cls, value, **kwargs):
        ret = super().to_python(value, **kwargs)
        if not isinstance(ret, list):
            logger.error(f"Got a non-list value type {type(ret)} from {ret}, defaulting to []")
            ret = []

        valid_values = []
        for setting_value in _setting_list(getattr(settings, cls.setting_name, [])):
            invalid_reason = cls.validator(setting_value)
            if invalid_reason is None:
                valid_values.append(setting_value)
            else:
                logger.error(f"{cls.setting_label} has an invalid value: {invalid_reason}")

        # Deduplicate string origins in O(n); preserve other JSON values so
        # preference validation can return its normal bad-type error.
        merged_values = []
        seen_values = set()
        for value in valid_values + ret:
            if not isinstance(value, str):
                merged_values.append(value)
            elif value not in seen_values:
                seen_values.add(value)
                merged_values.append(value)
        return merged_values

    @classmethod
    def to_python_for_save(cls, value, **kwargs):
        """Parse the submitted value without applying the settings union.

        Declared explicitly because the settings API looks for this attribute.
        Validation and the stored preference then cover only what the
        administrator submitted; settings values are subtracted in to_db and
        merged back in on read.
        """
        return JSONSerializer.to_python(value, **kwargs)

    @classmethod
    def to_db(cls, value, **kwargs):
        setting_values = {item for item in _setting_list(getattr(settings, cls.setting_name, [])) if isinstance(item, str)}
        save_values = []
        seen_values = set()
        for item in value:
            if item in setting_values or item in seen_values:
                continue
            seen_values.add(item)
            save_values.append(item)
        return super().to_db(save_values, **kwargs)


class CSRFSerializer(SettingsMergedListSerializer):
    setting_name = "CSRF_TRUSTED_ORIGINS"
    setting_label = "CSRF_TRUSTED_ORIGINS"
    validator = staticmethod(check_csrf_origin)


class CORSOriginsSerializer(SettingsMergedListSerializer):
    setting_name = "CORS_ALLOWED_ORIGINS"
    setting_label = "CORS_ALLOWED_ORIGINS"
    validator = staticmethod(check_cors_origin)


class CORSRegexSerializer(SettingsMergedListSerializer):
    setting_name = "CORS_ALLOWED_ORIGIN_REGEXES"
    setting_label = "CORS_ALLOWED_ORIGIN_REGEXES"
    validator = staticmethod(check_cors_regex)


class SettingsMergedBooleanSerializer(BooleanSerializer):
    setting_name = None

    @classmethod
    def to_python(cls, value, **kwargs):
        stored_value = super().to_python(value, **kwargs)
        return _setting_bool(getattr(settings, cls.setting_name, False)) or stored_value

    @classmethod
    def to_python_for_save(cls, value, **kwargs):
        """Parse the submitted value without applying the settings override.

        The settings API uses this so a UI save records the value the
        administrator submitted. The settings value remains an override when
        the preference is read back.
        """
        return super().to_python(value, **kwargs)


class CORSAllowAllSerializer(SettingsMergedBooleanSerializer):
    setting_name = "CORS_ALLOW_ALL_ORIGINS"


class CORSAllowCredentialsSerializer(SettingsMergedBooleanSerializer):
    setting_name = "CORS_ALLOW_CREDENTIALS"
