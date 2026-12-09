"""Unit tests for Envoy REST control plane helpers (no HTTP)."""

import hashlib
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.utils import NotSupportedError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from envoy.config.listener.v3.listener_pb2 import Listener
from envoy.extensions.filters.http.cors.v3 import cors_pb2
from envoy.extensions.filters.network.http_connection_manager.v3 import http_connection_manager_pb2
from google.protobuf import symbol_database
from google.protobuf.json_format import ParseDict

from aap_gateway_api.common.envoy import CORS_FILTER
from aap_gateway_api.models import Route
from aap_gateway_api.models.ca_certificate import CACertificate
from aap_gateway_api.utils.cors import build_cors_policy
from aap_gateway_api.utils.xds_configs import SDS_SECRET_CONFIG_NAME
from aap_gateway_api.views.api.envoy.rest_control_plane import (
    XDS_CACHE_KEY_CDS,
    XDS_CACHE_KEY_LDS,
    XDS_CACHE_KEY_LDS_V2,
    XDS_CACHE_KEY_SDS,
    SecretDiscoverServiceView,
    XDSView,
    _cors_policy_fingerprint,
    _sanitize_for_log,
)


@pytest.fixture(autouse=True)
def _isolate_xds_state():
    """Clear cached preference values and xDS entries between tests."""
    from django.core.cache import cache

    from aap_gateway_api.preferences import gateway_preference_registry

    manager = gateway_preference_registry.manager()
    preference_keys = [
        manager.get_cache_key("configuration", name)
        for name in (
            "CORS_ALLOWED_ORIGINS",
            "CORS_ALLOWED_ORIGIN_REGEXES",
            "CORS_ALLOW_ALL_ORIGINS",
            "CORS_ALLOW_CREDENTIALS",
        )
    ]
    cache.delete_many(
        preference_keys
        + [
            XDS_CACHE_KEY_CDS,
            XDS_CACHE_KEY_LDS,
            XDS_CACHE_KEY_LDS_V2,
            XDS_CACHE_KEY_SDS,
        ]
    )


@pytest.fixture
def secret_view():
    return SecretDiscoverServiceView()


@pytest.mark.django_db
def test_cds_cache_hit_returns_cached_response(unauthenticated_api_client, full_service_hierarchy_controller):
    """Second CDS call returns cached response without hitting the DB."""
    from django.core.cache import cache

    url = reverse("cds")
    first = unauthenticated_api_client.post(url, data={})
    assert first.status_code == 200
    assert cache.get(XDS_CACHE_KEY_CDS) is not None
    second = unauthenticated_api_client.post(url, data={})
    assert second.status_code == 200
    assert second.data == first.data


@pytest.mark.django_db
def test_lds_cache_hit_returns_cached_response(unauthenticated_api_client, full_service_hierarchy_controller):
    """Second LDS call returns cached response without hitting the DB."""
    from django.core.cache import cache

    url = reverse("lds")
    first = unauthenticated_api_client.post(url, data={})
    assert first.status_code == 200
    assert cache.get(XDS_CACHE_KEY_LDS_V2) is not None
    second = unauthenticated_api_client.post(url, data={})
    assert second.status_code == 200
    assert second.data == first.data


def _lds_cors_origin(response):
    resource = dict(response.data["resources"][0])
    resource.pop("@type", None)
    listener = Listener()
    ParseDict(resource, listener, descriptor_pool=symbol_database.Default().pool)
    http_connection_manager = http_connection_manager_pb2.HttpConnectionManager()
    listener.filter_chains[0].filters[0].typed_config.Unpack(http_connection_manager)
    cors_config = http_connection_manager.route_config.virtual_hosts[0].typed_per_filter_config[CORS_FILTER]
    cors_policy = cors_pb2.CorsPolicy()
    cors_config.Unpack(cors_policy)
    return cors_policy.allow_origin_string_match[0].exact


@pytest.mark.django_db
def test_lds_cache_rebuilds_when_cors_policy_changes(unauthenticated_api_client, full_service_hierarchy_controller):
    """A cached listener is rebuilt when the CORS settings no longer match it.

    xDS cache entries never expire, so a settings-file or operator
    extra_settings change followed by a restart must still take effect even
    when the old entry survived the restart.
    """
    from django.core.cache import cache

    cache.delete(XDS_CACHE_KEY_LDS_V2)
    url = reverse("lds")

    with override_settings(CORS_ALLOWED_ORIGINS=["https://first.example.com"]):
        first = unauthenticated_api_client.post(url, data={})
        assert first.status_code == 200
        assert _lds_cors_origin(first) == "https://first.example.com"
        cached = cache.get(XDS_CACHE_KEY_LDS_V2)
        assert cached["fingerprint"] == _cors_policy_fingerprint(build_cors_policy())

    with override_settings(CORS_ALLOWED_ORIGINS=["https://second.example.com"]):
        second = unauthenticated_api_client.post(url, data={})

    assert second.status_code == 200
    assert _lds_cors_origin(second) == "https://second.example.com"


@pytest.mark.django_db
def test_sds_cache_hit_returns_cached_response(unauthenticated_api_client):
    """Second SDS call returns cached response."""
    from django.core.cache import cache

    url = reverse("sds")
    first = unauthenticated_api_client.post(url, data={})
    assert first.status_code == 200
    assert cache.get(XDS_CACHE_KEY_SDS) is not None
    second = unauthenticated_api_client.post(url, data={})
    assert second.status_code == 200
    assert second.data == first.data


@pytest.mark.django_db
def test_lds_no_gateway_cluster(unauthenticated_api_client, full_service_hierarchy_controller):
    """LDS succeeds when no GATEWAY ServiceCluster exists."""
    from aap_gateway_api.models.service_cluster import ServiceCluster
    from aap_gateway_api.models.service_type import DefaultServiceType

    ServiceCluster.objects.filter(service_type__name=DefaultServiceType.GATEWAY.value).delete()
    url = reverse("lds")
    response = unauthenticated_api_client.post(url, data={})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "url_name,raw_uri",
    [
        ("lds", "/v3%2Fdiscovery:listeners"),
        ("lds", "/v3/discovery%3Alisteners"),
        ("cds", "/v3%2Fdiscovery:clusters"),
        ("sds", "/v3/discovery%3Asecrets"),
    ],
)
@pytest.mark.parametrize("meta_key", ["RAW_URI", "REQUEST_URI"])
@pytest.mark.django_db
def test_xds_views_reject_percent_encoded_paths(unauthenticated_api_client, url_name, raw_uri, meta_key):
    """Percent-encoded reserved characters must not reach an xDS view.

    Envoy does not decode reserved characters when matching listener routes,
    so an encoded spelling slips past the listener deny route while the WSGI
    server still decodes it into the xDS namespace.
    """
    response = unauthenticated_api_client.post(reverse(url_name), data={}, **{meta_key: raw_uri})

    assert response.status_code == 404


@pytest.mark.parametrize("raw_suffix", ["", "?foo=bar"])
@pytest.mark.parametrize("meta_key", ["RAW_URI", "REQUEST_URI"])
@pytest.mark.django_db
def test_xds_views_accept_canonical_path(unauthenticated_api_client, raw_suffix, meta_key):
    """The canonical spelling Envoy sends is still served."""
    path = reverse("lds")
    response = unauthenticated_api_client.post(path, data={}, **{meta_key: path + raw_suffix})

    assert response.status_code == 200


@pytest.mark.django_db
def test_xds_views_sanitize_rejection_log(unauthenticated_api_client, caplog):
    """The rejected request target must not be able to forge log lines."""
    raw_uri = "/v3%2Fdiscovery:listeners\r\nFAKE LOG LINE" + "A" * 500

    response = unauthenticated_api_client.post(reverse("lds"), data={}, RAW_URI=raw_uri)

    assert response.status_code == 404
    message = next(record.getMessage() for record in caplog.records if "Rejecting percent-encoded xDS path" in record.getMessage())
    assert "\r" not in message
    assert "\n" not in message
    assert "FAKE LOG LINE" in message
    assert len(message) < 250


@pytest.mark.parametrize("value", [None, ""])
def test_sanitize_for_log_handles_empty_values(value):
    """A missing request target sanitizes to an empty string."""
    assert _sanitize_for_log(value) == ""


@pytest.mark.django_db
def test_cds_empty_response_not_cached_during_bootstrap(unauthenticated_api_client):
    """CDS does not cache empty responses during bootstrap (before routes exist)."""
    from django.core.cache import cache

    cache.clear()
    url = reverse("cds")
    # First call with no routes in DB
    first = unauthenticated_api_client.post(url, data={})
    assert first.status_code == 200
    # Cache should be empty since there are no routes
    assert cache.get(XDS_CACHE_KEY_CDS) is None


@pytest.mark.django_db
def test_lds_empty_response_not_cached_during_bootstrap(unauthenticated_api_client):
    """LDS does not cache empty responses during bootstrap (before HTTPPorts exist)."""
    from django.core.cache import cache

    cache.clear()
    url = reverse("lds")
    # First call with no HTTPPorts in DB
    first = unauthenticated_api_client.post(url, data={})
    assert first.status_code == 200
    # Cache should be empty since there are no ports
    assert cache.get(XDS_CACHE_KEY_LDS_V2) is None


@pytest.mark.django_db
def test_lds_includes_cors_policy(unauthenticated_api_client, full_service_hierarchy_controller):
    from django.core.cache import cache

    cache.delete_many([XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2])
    with override_settings(CORS_ALLOWED_ORIGINS=["https://app.example.com"]):
        response = unauthenticated_api_client.post(reverse("lds"), data={})

    assert response.status_code == 200
    resource = dict(response.data["resources"][0])
    resource.pop("@type", None)
    listener = Listener()
    ParseDict(resource, listener, descriptor_pool=symbol_database.Default().pool)

    http_connection_manager = http_connection_manager_pb2.HttpConnectionManager()
    listener.filter_chains[0].filters[0].typed_config.Unpack(http_connection_manager)
    assert any(http_filter.name == CORS_FILTER for http_filter in http_connection_manager.http_filters)

    cors_config = http_connection_manager.route_config.virtual_hosts[0].typed_per_filter_config[CORS_FILTER]
    cors_policy = cors_pb2.CorsPolicy()
    cors_config.Unpack(cors_policy)
    assert cors_policy.allow_origin_string_match[0].exact == "https://app.example.com"
    response_headers = http_connection_manager.route_config.virtual_hosts[0].response_headers_to_add
    assert any(header.header.key == "vary" and header.header.value == "Origin" for header in response_headers)
    assert sorted(http_connection_manager.route_config.virtual_hosts[0].response_headers_to_remove) == [
        "access-control-allow-credentials",
        "access-control-allow-headers",
        "access-control-allow-methods",
        "access-control-allow-origin",
        "access-control-allow-private-network",
        "access-control-expose-headers",
        "access-control-max-age",
    ]


@pytest.mark.django_db
def test_lds_survives_invalid_cors_regex_setting(unauthenticated_api_client, full_service_hierarchy_controller):
    from django.core.cache import cache

    cache.delete_many([XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2])
    with override_settings(CORS_ALLOWED_ORIGIN_REGEXES=["("]):
        response = unauthenticated_api_client.post(reverse("lds"), data={})

    assert response.status_code == 200
    resource = dict(response.data["resources"][0])
    resource.pop("@type", None)
    listener = Listener()
    ParseDict(resource, listener, descriptor_pool=symbol_database.Default().pool)

    http_connection_manager = http_connection_manager_pb2.HttpConnectionManager()
    listener.filter_chains[0].filters[0].typed_config.Unpack(http_connection_manager)
    assert all(http_filter.name != CORS_FILTER for http_filter in http_connection_manager.http_filters)
    assert not http_connection_manager.route_config.virtual_hosts[0].response_headers_to_remove


@pytest.mark.django_db
def test_get_qs_returns_one_deterministic_row_per_name_on_mssql(full_service_hierarchy_controller, randname, monkeypatch):
    route = full_service_hierarchy_controller.route
    duplicate_route = Route.objects.create(
        name=randname("same-cluster"),
        http_port=route.http_port,
        service_cluster=route.service_cluster,
        service_port=route.service_port,
        is_service_https=route.is_service_https,
        service_path=route.service_path,
        gateway_path=randname("duplicate-gateway-path"),
        node_tags=route.node_tags,
    )
    assert duplicate_route.envoy_cluster_name == route.envoy_cluster_name

    request = RequestFactory().post("/", {"resource_names": "*"})
    monkeypatch.setattr(connection, "vendor", "microsoft")
    with patch.object(connection.ops, "distinct_sql", side_effect=NotSupportedError("DISTINCT ON is not supported")) as distinct_sql:
        rows = list(XDSView().get_qs(request, Route, "envoy_cluster_name").filter(envoy_cluster_name=route.envoy_cluster_name))

    assert [item.pk for item in rows] == [min(route.pk, duplicate_route.pk)]
    distinct_sql.assert_not_called()


@pytest.mark.django_db
def test_cds_bootstrap_recovery_path(unauthenticated_api_client, full_service_hierarchy_controller):
    """CDS bootstrap → recovery: empty initially, then populated after resources created."""
    from django.core.cache import cache

    from aap_gateway_api.models import HTTPPort, Route
    from aap_gateway_api.models.service_cluster import ServiceCluster
    from aap_gateway_api.models.service_type import DefaultServiceType, ServiceType

    Route.objects.all().delete()
    cache.clear()

    url = reverse("cds")

    # Step 1: Poll with empty DB (bootstrap phase)
    empty_response = unauthenticated_api_client.post(url, data={})
    assert empty_response.status_code == 200
    assert cache.get(XDS_CACHE_KEY_CDS) is None  # Empty response NOT cached
    # Verify response is truly empty (no resources)
    assert "resources" not in empty_response.data or len(empty_response.data.get("resources", [])) == 0

    # Step 2: Create resources (operator reconciles)

    st, _ = ServiceType.objects.get_or_create(name=DefaultServiceType.CONTROLLER.value)
    sc = ServiceCluster.objects.create(name="test-cluster", service_type=st)
    http_port = HTTPPort.objects.create(name="test-port-8001", number=8001)
    Route.objects.create(
        name="test-route",
        http_port=http_port,
        service_cluster=sc,
        service_port=8888,
        gateway_path="/",
        service_path="/",
        is_service_https=False,
    )

    # Step 3: Poll again (recovery phase) — should now get non-empty response and cache it
    populated_response = unauthenticated_api_client.post(url, data={})
    assert populated_response.status_code == 200
    # Response now has resources
    assert "resources" in populated_response.data
    assert len(populated_response.data.get("resources", [])) > 0
    # Cache should now be populated
    cached = cache.get(XDS_CACHE_KEY_CDS)
    assert cached is not None
    assert cached == populated_response.data


@pytest.mark.django_db
def test_lds_bootstrap_recovery_path(unauthenticated_api_client, full_service_hierarchy_controller):
    """LDS bootstrap → recovery: empty initially, then populated after resources created."""
    from django.core.cache import cache

    from aap_gateway_api.models import HTTPPort, Route
    from aap_gateway_api.models.service_cluster import ServiceCluster
    from aap_gateway_api.models.service_type import DefaultServiceType, ServiceType

    HTTPPort.objects.all().delete()
    cache.clear()

    url = reverse("lds")

    # Step 1: Poll with empty DB (bootstrap phase)
    empty_response = unauthenticated_api_client.post(url, data={})
    assert empty_response.status_code == 200
    assert cache.get(XDS_CACHE_KEY_LDS_V2) is None  # Empty response NOT cached
    # Verify response is truly empty (no resources)
    assert "resources" not in empty_response.data or len(empty_response.data.get("resources", [])) == 0

    # Step 2: Create resources (operator reconciles)
    st, _ = ServiceType.objects.get_or_create(name=DefaultServiceType.GATEWAY.value)
    sc = ServiceCluster.objects.create(name="test-gw-cluster", service_type=st)
    http_port = HTTPPort.objects.create(
        name="port-8000",
        number=8000,
    )

    Route.objects.create(
        name="test-gw-route",
        http_port=http_port,
        service_cluster=sc,
        service_port=8888,
        gateway_path="/",
        service_path="/",
        is_service_https=False,
    )

    # Step 3: Poll again (recovery phase) — should now get non-empty response and cache it
    populated_response = unauthenticated_api_client.post(url, data={})
    assert populated_response.status_code == 200
    # Response now has resources
    assert "resources" in populated_response.data
    assert len(populated_response.data.get("resources", [])) > 0
    # Cache should now be populated
    cached = cache.get(XDS_CACHE_KEY_LDS_V2)
    assert cached is not None
    assert cached["fingerprint"] == _cors_policy_fingerprint(build_cors_policy())
    assert cached["data"] == populated_response.data


@pytest.mark.parametrize(
    "setup_certs",
    [
        pytest.param(lambda randname: None, id="no_ca_rows"),
        pytest.param(
            lambda randname: CACertificate.objects.create(
                name=randname("empty_pem"),
                pem_data="",
                sha256=hashlib.sha256(b"").hexdigest(),
            ),
            id="empty_pem_data",
        ),
        pytest.param(
            lambda randname: CACertificate.objects.create(
                name=randname("whitespace_pem"),
                pem_data="   \n\t  ",
                sha256=hashlib.sha256(b"   \n\t  ").hexdigest(),
            ),
            id="whitespace_only_pem",
        ),
    ],
)
@pytest.mark.django_db
def test_collect_db_ca_certs_no_usable_pem(secret_view, randname, setup_certs):
    CACertificate.objects.all().delete()
    setup_certs(randname)
    secret = secret_view._collect_db_ca_certs()
    assert secret["name"] == SDS_SECRET_CONFIG_NAME
    vc = secret["validation_context"]
    assert "trusted_ca" not in vc


@pytest.mark.django_db
def test_collect_db_ca_certs_with_pem_data(secret_view, randname):
    CACertificate.objects.all().delete()
    pem_a = "-----BEGIN CERTIFICATE-----\naaa\n-----END CERTIFICATE-----"
    pem_b = "-----BEGIN CERTIFICATE-----\nbbb\n-----END CERTIFICATE-----"
    CACertificate.objects.create(
        name=randname("ca_a"),
        pem_data=pem_a,
        sha256=hashlib.sha256(pem_a.encode()).hexdigest(),
    )
    CACertificate.objects.create(
        name=randname("ca_b"),
        pem_data=pem_b,
        sha256=hashlib.sha256(pem_b.encode()).hexdigest(),
    )
    secret = secret_view._collect_db_ca_certs()
    assert secret["validation_context"]["trusted_ca"]["inline_string"] == f"{pem_a}\n{pem_b}"


@pytest.mark.django_db
def test_collect_db_ca_certs_skips_empty_mixed_with_valid(secret_view, randname):
    CACertificate.objects.all().delete()
    pem = "-----BEGIN CERTIFICATE-----\nccc\n-----END CERTIFICATE-----"
    CACertificate.objects.create(
        name=randname("empty"),
        pem_data="",
        sha256=hashlib.sha256(b"").hexdigest(),
    )
    CACertificate.objects.create(
        name=randname("valid"),
        pem_data=pem,
        sha256=hashlib.sha256(pem.encode()).hexdigest(),
    )
    secret = secret_view._collect_db_ca_certs()
    assert secret["validation_context"]["trusted_ca"]["inline_string"] == pem


@pytest.mark.django_db
def test_lds_ignores_legacy_cache_entry(unauthenticated_api_client, full_service_hierarchy_controller):
    """An entry written by an older release under xds:lds is never served."""
    from django.core.cache import cache

    legacy_response = {"resources": []}
    cache.delete_many([XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2])
    cache.set(XDS_CACHE_KEY_LDS, legacy_response)

    response = unauthenticated_api_client.post(reverse("lds"), data={})

    assert response.status_code == 200
    assert response.data.get("resources")
    assert cache.get(XDS_CACHE_KEY_LDS) == legacy_response
    assert cache.get(XDS_CACHE_KEY_LDS_V2)["fingerprint"]


@pytest.mark.django_db
def test_lds_cache_entry_has_ttl(monkeypatch, unauthenticated_api_client, full_service_hierarchy_controller):
    """The v2 entry expires so an old pod's port change cannot pin it forever."""
    from types import SimpleNamespace

    from aap_gateway_api.views.api.envoy import rest_control_plane

    calls = {}

    def _set(key, value, timeout=None, **kwargs):
        calls["timeout"] = timeout

    fake_cache = SimpleNamespace(get=lambda key, default=None: None, set=_set, delete_many=lambda keys: None)
    monkeypatch.setattr(rest_control_plane, "cache", fake_cache)

    response = unauthenticated_api_client.post(reverse("lds"), data={})

    assert response.status_code == 200
    assert calls["timeout"] == rest_control_plane.XDS_LDS_CACHE_TIMEOUT
