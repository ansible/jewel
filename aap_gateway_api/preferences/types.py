import logging
import sys
from pathlib import Path

from ansible_base.lib.utils.validation import validate_image_data
from cryptography.hazmat.primitives import serialization
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.forms import JSONField
from django.utils.translation import gettext as _
from dynamic_preferences import types
from rest_framework.fields import ListField

from aap_gateway_api.preferences.serializers import (
    CORSAllowAllSerializer,
    CORSAllowCredentialsSerializer,
    CORSOriginsSerializer,
    CORSRegexSerializer,
    CSRFSerializer,
    JSONSerializer,
)
from aap_gateway_api.utils.requests import CORS_MAX_ORIGIN_REGEXES, CORS_MAX_ORIGINS, check_cors_origin, check_cors_regex, check_csrf_origin

logger = logging.getLogger("aap.gateway.preference_types")


class URLPreference(types.StringPreference):
    def validate(self, value):
        if not self.required and not value:
            # If this preference is not required and we didn't get a value we can just return
            #  because '' or None is not a valid URL and will trip up the URLValidator
            return value

        try:
            validator = URLValidator(schemes=["https", "http"])
            validator(value)
        except ValidationError:
            raise ValidationError(_("%(value)s is not a valid URL") % {"value": value})

        return value


class AbsolutePathOrURLPreference(URLPreference):
    def validate(self, value):
        try:
            super().validate(value)
            return value
        except ValidationError:
            # If the super couldn't validate it, maybe its just a path
            path = Path(value)
            if path.is_absolute():
                return value
            else:
                raise ValidationError(_("%(value)s is not a valid URL or absolute path") % {"value": value})


class PEMPrivateKeyPreference(types.LongStringPreference):
    def validate(self, value):
        logger.debug("Validating PEM private key")
        try:
            serialization.load_pem_private_key(bytes(value, "UTF-8"), password=None)
        except Exception:
            logger.exception("Unable to load private key from PEM key")
            raise ValidationError(_("Unable to load private key from PEM key"))

        return value


class MimeTypedImagePreference(types.LongStringPreference):
    def validate(self, value):
        """Check that an uploaded image file is valid data and in valid format"""
        validate_image_data(value)
        return value


class FloatRangePreference(types.FloatPreference):
    DEFAULT_MIN_VALUE = sys.float_info.min
    DEFAULT_MAX_VALUE = sys.float_info.max

    def validate(self, value):
        min_value = getattr(self, 'min_value', self.DEFAULT_MIN_VALUE)
        max_value = getattr(self, 'max_value', self.DEFAULT_MAX_VALUE)

        if value < min_value or value > max_value:
            raise ValidationError(_(f"Must be a float between {min_value} and {max_value}"))


class IntRangePreference(types.IntegerPreference):
    DEFAULT_MIN_VALUE = 0
    DEFAULT_MAX_VALUE = 100

    def validate(self, value):
        min_value = getattr(self, 'min_value', self.DEFAULT_MIN_VALUE)
        max_value = getattr(self, 'max_value', self.DEFAULT_MAX_VALUE)

        """Validate the value is between the min and max values"""
        if value < min_value or value > max_value:
            raise ValidationError(_("Must be an integer between %(min)d and %(max)d") % {"min": min_value, "max": max_value})


class JSONPreference(types.BasePreferenceType):
    field_class = JSONField
    serializer = JSONSerializer


class StringListPreference(JSONPreference):
    field_class = ListField
    serializer = JSONSerializer
    _validation_error_bad_type_text = _('Input must be a list of strings. ex: ["list", "of", "strings"]')

    # Provide helper to override, if you just want to change the error message to a subclass-specific error
    # when running superclass validation and it fails to even be a list of strings
    def _raise_bad_type_validation_error(self):
        raise ValidationError(self._validation_error_bad_type_text)

    def validate(self, value):
        if not isinstance(value, list):
            self._raise_bad_type_validation_error()

        for item in value:
            if not isinstance(item, str):
                self._raise_bad_type_validation_error()


class OriginListPreference(StringListPreference):
    serializer = None
    validator = staticmethod(check_csrf_origin)
    max_items = None
    _validation_error_bad_type_text = _('Must be a list of valid origins such as: ["https://localhost", "*", "https://*.example.com"]')

    def validate(self, value, **kwargs):
        try:
            super().validate(value)
        except ValidationError:
            raise ValidationError(self._validation_error_bad_type_text)

        if self.max_items and len(value) > self.max_items:
            raise ValidationError(_("Must contain at most %(max)d origins.") % {"max": self.max_items})

        errors = []
        for item in value:
            error = self.validator(item)
            if error:
                errors.append(error)

        if errors:
            raise ValidationError(errors)

        return value


class CSRFListPreference(OriginListPreference):
    serializer = CSRFSerializer


class CORSOriginsPreference(OriginListPreference):
    serializer = CORSOriginsSerializer
    validator = staticmethod(check_cors_origin)
    max_items = CORS_MAX_ORIGINS


class CORSRegexListPreference(StringListPreference):
    serializer = CORSRegexSerializer
    max_items = CORS_MAX_ORIGIN_REGEXES
    _validation_error_bad_type_text = _('Must be a list of valid regular expressions.')

    def validate(self, value, **kwargs):
        try:
            super().validate(value)
        except ValidationError:
            raise ValidationError(self._validation_error_bad_type_text)

        if len(value) > self.max_items:
            raise ValidationError(_("Must contain at most %(max)d regular expressions.") % {"max": self.max_items})

        errors = []
        for item in value:
            error = check_cors_regex(item)
            if error:
                errors.append(error)

        if errors:
            raise ValidationError(errors)

        return value


class CORSAllowAllPreference(types.BooleanPreference):
    serializer = CORSAllowAllSerializer


class CORSAllowCredentialsPreference(types.BooleanPreference):
    serializer = CORSAllowCredentialsSerializer
