import uuid
from typing import Any


def is_valid_uuid(value: Any) -> bool:
    """Return whether a value can be parsed as a UUID."""
    try:
        uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return False
    return True
