from unittest.mock import Mock

import pytest

from aap_gateway_api.utils.rbac import is_global_role, is_remote_role


@pytest.mark.parametrize(
    ('content_type', 'expected'),
    [
        (None, True),
        (Mock(), False),
    ],
)
def test_is_global_role(content_type, expected):
    role_definition = Mock(content_type=content_type)

    assert is_global_role(role_definition) is expected


@pytest.mark.parametrize(
    ('content_type', 'expected'),
    [
        (None, False),
        (Mock(is_remote=False), False),
        (Mock(is_remote=True), True),
    ],
)
def test_is_remote_role(content_type, expected):
    role_definition = Mock(content_type=content_type)

    assert is_remote_role(role_definition) is expected
