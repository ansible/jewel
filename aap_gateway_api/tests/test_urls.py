from importlib import import_module, reload
from unittest import mock

import pytest
from django.test import override_settings
from django.urls import clear_url_caches


@pytest.fixture
def gateway_urls():
    urls_module = import_module("aap_gateway_api.urls")
    original_module_globals = dict(urls_module.__dict__)
    clear_url_caches()
    yield urls_module
    urls_module.__dict__.clear()
    urls_module.__dict__.update(original_module_globals)
    clear_url_caches()


@pytest.mark.parametrize(
    "setting",
    [
        True,
        False,
    ],
)
def test_ddt_urls(gateway_urls, setting):
    with override_settings(ENABLE_DJANGO_DEBUG_TOOLBAR=setting):
        with mock.patch('debug_toolbar.toolbar.debug_toolbar_urls', return_value=['added']):
            reload(gateway_urls)

            found_url = 'added' in gateway_urls.urlpatterns
            assert found_url is setting
