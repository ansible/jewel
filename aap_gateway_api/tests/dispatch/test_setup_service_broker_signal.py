"""Tests for the post_migrate receiver that provisions the Service Broker.

The receiver's contract: provision the default database alias after forward
migrations only, and let every provisioning failure fail ``migrate`` — the
failure contract of a migration, not a warning.
"""

from unittest import mock

import pytest
from django.apps import apps


def _signal_kwargs(**overrides):
    """post_migrate signal kwargs as Django's migrate command sends them."""
    kwargs = {
        "sender": None,
        "app_config": apps.get_app_config("aap_gateway_api"),
        "verbosity": 0,
        "interactive": False,
        "using": "default",
        "plan": [],
    }
    kwargs.update(overrides)
    return kwargs


def test_receiver_provisions_default_alias():
    from aap_gateway_api.signals.service_broker import setup_service_broker

    with mock.patch("aap_gateway_api.signals.service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs())
    provision.assert_called_once_with(using="default")


def test_receiver_skips_when_plan_absent():
    """flush also emits post_migrate, without a plan — must not provision."""
    from aap_gateway_api.signals.service_broker import setup_service_broker

    kwargs = _signal_kwargs()
    del kwargs["plan"]
    with mock.patch("aap_gateway_api.signals.service_broker.provision_service_broker") as provision:
        setup_service_broker(**kwargs)
    provision.assert_not_called()


def test_receiver_skips_rollback_plan():
    from aap_gateway_api.signals.service_broker import setup_service_broker

    with mock.patch("aap_gateway_api.signals.service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs(plan=[(mock.Mock(), True)]))
    provision.assert_not_called()


def test_receiver_skips_non_default_alias():
    from aap_gateway_api.signals.service_broker import setup_service_broker

    with mock.patch("aap_gateway_api.signals.service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs(using="other"))
    provision.assert_not_called()


def test_receiver_propagates_provisioning_errors():
    from aap_gateway_api.signals.service_broker import setup_service_broker

    kwargs = _signal_kwargs()
    with mock.patch(
        "aap_gateway_api.signals.service_broker.provision_service_broker",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            setup_service_broker(**kwargs)


@mock.patch("aap_gateway_api.apps._clear_xds_cache_on_startup")
@mock.patch("dispatcherd.config.setup")
@mock.patch("django.db.models.signals.post_migrate.connect")
@mock.patch("dynamic_preferences.signals.preference_updated.connect")
def test_ready_connects_receiver(mock_pref_updated_connect, mock_post_migrate_connect, mock_dispatcherd_setup, mock_clear_xds_cache):
    from aap_gateway_api.apps import MyAppConfig, _setup_service_broker

    config = MyAppConfig.create("aap_gateway_api")
    config.ready()

    connected = [call.args[0] for call in mock_post_migrate_connect.call_args_list]
    assert _setup_service_broker in connected
