import uuid

import pytest

from aap_gateway_api.utils.uuids import is_valid_uuid


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('8bb84a87-62d9-479f-a2f1-f3bceea29099', True),
        (uuid.UUID('8bb84a87-62d9-479f-a2f1-f3bceea29099'), True),
        ('not-a-uuid', False),
        (None, False),
        (42, False),
        (['8bb84a87-62d9-479f-a2f1-f3bceea29099'], False),
    ],
)
def test_is_valid_uuid(value, expected):
    assert is_valid_uuid(value) is expected
