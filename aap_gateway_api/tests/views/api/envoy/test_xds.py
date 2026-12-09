import pytest
from django.urls import reverse
from rest_framework.exceptions import NotFound
from rest_framework.renderers import JSONRenderer
from rest_framework.views import exception_handler

from aap_gateway_api.models import AdditionalRoute, HTTPPort, ServiceAPIRoute, ServiceNode

API_PORT_NAME = "port-9080"


@pytest.fixture(autouse=True)
def _clear_xds_cache():
    """Isolate xDS responses: transaction rollback leaves no commit to invalidate."""
    from django.core.cache import cache

    from aap_gateway_api.views.api.envoy.rest_control_plane import XDS_CACHE_KEY_CDS, XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2, XDS_CACHE_KEY_SDS

    cache.delete_many([XDS_CACHE_KEY_CDS, XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2, XDS_CACHE_KEY_SDS])
    yield


def _first_matching_route(routes, path):
    for route in routes:
        match = route["match"]
        if "prefix" in match and path.startswith(match["prefix"]):
            return route
        if "path" in match and path == match["path"]:
            return route
    raise AssertionError(f"No route matched {path}")


def test_xds_listener_discover_service_httpport_count(unauthenticated_api_client):
    """
    There should be as many listeners as HTTPPorts.
    """

    for port in range(8080, 8085):
        HTTPPort.objects.create(name=f"port {port}", number=port)

    url = reverse("lds")
    response = unauthenticated_api_client.post(url, data={})
    assert response.status_code == 200
    assert len(response.data['resources']) == HTTPPort.objects.all().count()


@pytest.mark.parametrize("redirect_type", ["api", "service"])
def test_xds_api_port_redirects_bare_paths_to_slash(admin_api_client, service_api_route_controller, redirect_type):
    """Verify that bare API and service paths redirect to trailing slashes."""
    if redirect_type == "api":
        bare_path, redirect_path = "/api", "/api/"
    else:
        redirect_path = service_api_route_controller.gateway_path
        bare_path = redirect_path.rstrip("/")

    response = admin_api_client.post(reverse("lds"), data={})
    assert response.status_code == 200

    listener = next(resource for resource in response.data["resources"] if resource["name"] == API_PORT_NAME)
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]
    redirect = next(route for route in routes if route["match"] == {"path": bare_path})

    assert redirect["redirect"]["pathRedirect"] == redirect_path
    # Envoy omits MOVED_PERMANENTLY because it is the protobuf default.
    assert redirect["redirect"].get("responseCode", "MOVED_PERMANENTLY") == "MOVED_PERMANENTLY"
    assert redirect["typedPerFilterConfig"]["envoy.filters.http.ext_authz"]["disabled"] is True


def test_xds_non_api_port_has_no_redirects(admin_api_client, http_port_factory):
    """Non-API ports should not generate API redirects."""
    non_api_port = http_port_factory()

    response = admin_api_client.post(reverse("lds"), data={})
    listener = next(resource for resource in response.data["resources"] if resource["name"] == f"port-{non_api_port.number}")
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]

    assert not [route for route in routes if "redirect" in route]


def test_xds_service_route_without_trailing_slash_no_redirect(admin_api_client, service_api_route_controller):
    """Service routes without trailing slashes should not generate redirects."""
    service_api_route_controller.gateway_path = "/api/custom"
    service_api_route_controller.save()

    response = admin_api_client.post(reverse("lds"), data={})
    listener = next(resource for resource in response.data["resources"] if resource["name"] == API_PORT_NAME)
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]
    redirects = [route for route in routes if "redirect" in route and route["match"].get("path") == "/api/custom"]

    assert not redirects


def test_xds_api_port_redirects_each_service_route(admin_api_client, service_api_route_controller, service_api_route_hub):
    """Each service route should get its own trailing-slash redirect."""
    response = admin_api_client.post(reverse("lds"), data={})
    listener = next(resource for resource in response.data["resources"] if resource["name"] == API_PORT_NAME)
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]
    redirects = {route["match"]["path"]: route["redirect"]["pathRedirect"] for route in routes if "redirect" in route}

    assert redirects[service_api_route_controller.gateway_path.rstrip("/")] == service_api_route_controller.gateway_path
    assert redirects[service_api_route_hub.gateway_path.rstrip("/")] == service_api_route_hub.gateway_path


def test_xds_api_port_deduplicates_api_redirect(admin_api_client, service_api_route_controller):
    """A service route at /api/ must not duplicate the bare API redirect."""
    ServiceAPIRoute.objects.filter(pk=service_api_route_controller.pk).update(gateway_path="/api/")

    response = admin_api_client.post(reverse("lds"), data={})
    assert response.status_code == 200

    listener = next(resource for resource in response.data["resources"] if resource["name"] == API_PORT_NAME)
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]
    api_redirects = [route for route in routes if route["match"] == {"path": "/api"}]

    assert len(api_redirects) == 1


@pytest.mark.parametrize(
    "path",
    [
        "/v3/discovery:listeners",
        "/v3/discovery:clusters",
        "/v3/discovery:secrets",
        "/v3/discovery%3Alisteners",
        "/v3/any/future/discovery/path",
    ],
)
def test_xds_listener_does_not_proxy_discovery_requests(admin_api_client, http_api_port_factory, service_cluster_gateway, isolated_cache, path):
    """Envoy must not forward xDS REST requests to the gateway API.

    The gateway API route is a catch-all ("/"), so without an explicit deny
    route Envoy would proxy the whole xDS namespace through the public
    listener.
    """
    ServiceAPIRoute.objects.create(
        name="Gateway API catch-all",
        http_port=http_api_port_factory(),
        is_service_https=False,
        service_cluster=service_cluster_gateway,
        service_port=8000,
        service_path="/",
        envoy_cluster_name="gateway-api",
        api_slug="gateway",
    )

    response = admin_api_client.post(reverse("lds"), data={})
    assert response.status_code == 200

    listener = next(resource for resource in response.data["resources"] if resource["name"] == API_PORT_NAME)
    routes = listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]

    # The deny route only proves anything if the gateway catch-all is present
    # behind it; otherwise the discovery path would match nothing at all.
    assert any(route["match"].get("prefix") == "/" for route in routes)

    route = _first_matching_route(routes, path)
    assert "route" not in route
    assert route["directResponse"]["status"] == 404
    drf_404 = exception_handler(NotFound(), {})
    assert route["directResponse"]["body"]["inlineString"] == JSONRenderer().render(drf_404.data).decode()
    response_headers = {header["header"]["key"]: header["header"]["value"] for header in route["responseHeadersToAdd"]}
    assert response_headers["content-type"] == JSONRenderer.media_type
    assert route["typedPerFilterConfig"]["envoy.filters.http.ext_authz"]["disabled"] is True


def _listener_routes(admin_api_client, port_name=API_PORT_NAME):
    response = admin_api_client.post(reverse("lds"), data={})
    assert response.status_code == 200
    listener = next(resource for resource in response.data["resources"] if resource["name"] == port_name)
    return listener["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]


def _create_gateway_base_route(http_port, service_cluster, gateway_path="/aap/", service_path="/"):
    AdditionalRoute.objects.create(
        name="Gateway base route",
        http_port=http_port,
        service_cluster=service_cluster,
        service_port=8000,
        is_service_https=False,
        service_path=service_path,
        gateway_path=gateway_path,
    )


@pytest.mark.parametrize(
    "service_path,path",
    [
        ("/", "/aap/v3/discovery:listeners"),
        ("/", "/aap/v3/any/future/path"),
        ("/v3/", "/aap/discovery:listeners"),
        ("/v3/discovery:listeners", "/aap/"),
        ("/v3/discovery", "/aap/"),
    ],
)
def test_xds_listener_denies_discovery_under_gateway_route_base(
    admin_api_client, http_api_port_factory, service_cluster_gateway, isolated_cache, service_path, path
):
    """A route that proxies to the gateway must not re-expose the xDS namespace."""
    _create_gateway_base_route(http_api_port_factory(), service_cluster_gateway, service_path=service_path)

    route = _first_matching_route(_listener_routes(admin_api_client), path)

    assert "route" not in route
    assert route["directResponse"]["status"] == 404


def test_xds_listener_allows_other_services_under_similar_base(admin_api_client, http_api_port_factory, service_cluster_eda, isolated_cache):
    """Only routes that proxy to the gateway re-expose the xDS namespace."""
    _create_gateway_base_route(http_api_port_factory(), service_cluster_eda)

    route = _first_matching_route(_listener_routes(admin_api_client), "/aap/v3/discovery:listeners")

    assert "route" in route


def test_xds_listener_allows_gateway_route_rewriting_outside_namespace(admin_api_client, http_api_port_factory, service_cluster_gateway, isolated_cache):
    """A gateway route that rewrites elsewhere cannot reach xDS, so it is not denied."""
    _create_gateway_base_route(http_api_port_factory(), service_cluster_gateway, service_path="/api/gateway/")

    route = _first_matching_route(_listener_routes(admin_api_client), "/aap/v3/discovery:listeners")

    assert "route" in route


def test_xds_listener_discover_service_routes(unauthenticated_api_client, full_service_hierarchy_controller):
    """Verify that configured service routes are included in the listener."""
    url = reverse("lds")
    response = unauthenticated_api_client.post(url, data={})
    assert response.status_code == 200

    listener_routes = response.data['resources'][0]['filterChains'][0]['filters'][0]['typedConfig']['routeConfig']['virtualHosts'][0]['routes']
    listener_routes = [route for route in listener_routes if "directResponse" not in route and "redirect" not in route]
    sc_routes = full_service_hierarchy_controller.service_cluster.routes.all()
    assert sc_routes.count() > 0
    assert len(listener_routes) == sc_routes.count()

    for route in sc_routes:
        assert route.envoy_cluster_name in listener_routes[0]['route']['cluster']


@pytest.mark.parametrize("outlier_detection_enabled", [True, False])
def test_xds_cluster_discover_service_outlier_detection(outlier_detection_enabled, admin_api_client, full_service_hierarchy_controller):
    url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(url, {"outlier_detection_enabled": outlier_detection_enabled})
    assert response.status_code == 200

    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200
    assert bool("outlierDetection" in response.data['resources'][0]) == outlier_detection_enabled


@pytest.mark.django_db(transaction=True)
def test_xds_cluster_discover_service_sni(admin_api_client, full_service_hierarchy_controller):
    cds_url = reverse("cds")

    route_url = reverse("route-detail", kwargs={"pk": full_service_hierarchy_controller.route.pk})
    admin_api_client.patch(route_url, {"is_service_https": True})

    response = admin_api_client.post(cds_url, data={})
    assert response.status_code == 200
    assert 'sni' not in response.data['resources'][0]['transportSocket']['typedConfig']

    cluster_url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(cluster_url, {"upstream_hostname": "ebay.com"})
    assert response.status_code == 200

    response = admin_api_client.post(cds_url, data={})
    assert response.status_code == 200
    assert response.data['resources'][0]['transportSocket']['typedConfig']['sni'] == "ebay.com"


def test_xds_cluster_discover_service_dns(admin_api_client, full_service_hierarchy_controller):
    cluster_url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(cluster_url, {"dns_discovery_type": "LOGICAL_DNS", "dns_lookup_family": "V4_ONLY"})
    assert response.status_code == 200

    cds_url = reverse("cds")
    response = admin_api_client.post(cds_url, data={})
    assert response.status_code == 200
    assert response.data["resources"][0]["type"] == "LOGICAL_DNS"
    assert response.data["resources"][0]["dnsLookupFamily"] == "V4_ONLY"


def test_lds_listener_discover_service_service_type_auth_type(admin_api_client, full_service_hierarchy_controller):
    cluster_url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(cluster_url, {"service_type": 3, "auth_type": "TOKEN"})
    assert response.status_code == 200

    lds_url = reverse("lds")
    response = admin_api_client.post(lds_url, data={})
    assert response.status_code == 200

    routes = response.data["resources"][0]["filterChains"][0]["filters"][0]["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]
    route_config = next(route for route in routes if route.get("route", {}).get("cluster") == full_service_hierarchy_controller.route.envoy_cluster_name)
    assert route_config["typedPerFilterConfig"]["envoy.filters.http.ext_authz"]["checkSettings"]["contextExtensions"]["service_type"] == "hub"
    assert route_config["typedPerFilterConfig"]["envoy.filters.http.ext_authz"]["checkSettings"]["contextExtensions"]["auth_type"] == "TOKEN"


def test_xds_outlier_detection_params(admin_api_client, full_service_hierarchy_controller):
    url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})

    response = admin_api_client.patch(
        url,
        {
            "outlier_detection_interval_seconds": 200,
            "outlier_detection_base_ejection_time_seconds": 500,
            "outlier_detection_max_ejection_percent": 77,
        },
    )
    assert response.status_code == 200

    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200

    outlier_det = response.data['resources'][0]['outlierDetection']
    assert outlier_det['interval'] == '200s'
    assert outlier_det['baseEjectionTime'] == '500s'
    assert outlier_det['maxEjectionPercent'] == 77


@pytest.mark.parametrize("split_errors", [True, False])
def test_xds_outlier_detection_split_external_local_origin_errors(split_errors, admin_api_client, full_service_hierarchy_controller):
    """Verify that splitExternalLocalOriginErrors is included in the CDS outlier detection config."""
    url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(
        url,
        {"outlier_detection_split_external_local_origin_errors": split_errors},
    )
    assert response.status_code == 200

    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200

    outlier_det = response.data['resources'][0]['outlierDetection']
    if split_errors:
        assert outlier_det['splitExternalLocalOriginErrors'] is True
    else:
        # When False, Envoy's protobuf JSON serialization omits the field
        # since False is the protobuf default for boolean fields.
        assert outlier_det.get('splitExternalLocalOriginErrors', False) is False


def test_xds_outlier_detection_split_external_local_origin_errors_default(admin_api_client, full_service_hierarchy_controller):
    """Verify that splitExternalLocalOriginErrors defaults to true for new clusters."""
    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200

    outlier_det = response.data['resources'][0]['outlierDetection']
    assert outlier_det['splitExternalLocalOriginErrors'] is True


def test_xds_outlier_detection_consecutive_local_origin_failure_default(admin_api_client, full_service_hierarchy_controller):
    """Verify that consecutive local-origin ejection is disabled by default."""
    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200

    outlier_det = response.data['resources'][0]['outlierDetection']
    assert outlier_det['consecutiveLocalOriginFailure'] == 0
    # enforcing default is 100; 0 is the disable signal that always serializes.
    assert outlier_det['enforcingConsecutiveLocalOriginFailure'] == 0


@pytest.mark.parametrize("threshold", [0, 50])
def test_xds_outlier_detection_consecutive_local_origin_failure(threshold, admin_api_client, full_service_hierarchy_controller):
    """Verify that consecutiveLocalOriginFailure is always present in CDS, including explicit 0."""
    url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(
        url,
        {"outlier_detection_consecutive_local_origin_failure": threshold},
    )
    assert response.status_code == 200

    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200

    outlier_det = response.data['resources'][0]['outlierDetection']
    assert outlier_det['consecutiveLocalOriginFailure'] == threshold
    if threshold == 0:
        assert outlier_det['enforcingConsecutiveLocalOriginFailure'] == 0
    else:
        assert 'enforcingConsecutiveLocalOriginFailure' not in outlier_det


@pytest.mark.parametrize("health_checks_enabled", [True, False])
def test_xds_cluster_discover_service_health_checks_enabled(health_checks_enabled, admin_api_client, full_service_hierarchy_controller):
    url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
    response = admin_api_client.patch(url, {"health_checks_enabled": health_checks_enabled})
    assert response.status_code == 200

    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200
    assert bool("healthChecks" in response.data['resources'][0]) == health_checks_enabled


def test_xds_health_check_params(admin_api_client, full_service_hierarchy_controller, preference_manager):
    with preference_manager.set("proxy", "request_timeout", 10):
        url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
        response = admin_api_client.patch(
            url,
            {
                "health_check_timeout_seconds": 18,
                "health_check_unhealthy_threshold": 29,
                "health_check_healthy_threshold": 98,
            },
        )
        assert response.status_code == 200

        url = reverse("cds")
        response = admin_api_client.post(url, data={})
        assert response.status_code == 200

        health_checks = response.data['resources'][0]['healthChecks'][0]
        assert health_checks['timeout'] == '18s'
        assert health_checks['unhealthyThreshold'] == 29
        assert health_checks['healthyThreshold'] == 98


def test_xds_health_check_interval_floor(admin_api_client, full_service_hierarchy_controller, preference_manager):
    with preference_manager.set("proxy", "request_timeout", 30):
        url = reverse("service_cluster-detail", kwargs={"pk": full_service_hierarchy_controller.service_cluster.pk})
        response = admin_api_client.patch(
            url,
            {
                "health_check_timeout_seconds": 5,
                "health_check_interval_seconds": 10,
            },
        )
        assert response.status_code == 200

        url = reverse("cds")
        response = admin_api_client.post(url, data={})
        assert response.status_code == 200

        health_checks = response.data['resources'][0]['healthChecks'][0]
        assert health_checks['interval'] == '30s'
        assert health_checks['timeout'] == '30s'


@pytest.mark.django_db(transaction=True)
def test_xds_cluster_discover_service_route_tags(admin_api_client, full_service_hierarchy_controller, http_port_factory, randname):
    route = full_service_hierarchy_controller.route

    def cds_nodes():
        route.refresh_from_db()
        target_cluster = route.envoy_cluster_name
        url = reverse("cds")
        response = admin_api_client.post(url, data={})
        assert response.status_code == 200
        for resource in response.data['resources']:
            if resource['loadAssignment']['clusterName'] == target_cluster:
                lb_endpoints = resource['loadAssignment']['endpoints'][0].get('lbEndpoints', [])
                return [x['endpoint']['address']['socketAddress']['address'] for x in lb_endpoints]
        return []

    original_nodes = cds_nodes()
    assert len(original_nodes) == 1

    url = reverse("service_node-list")
    data = {"name": "Node 10.10.10.10 for Controller", "address": "10.10.10.10", "service_cluster": full_service_hierarchy_controller.service_cluster.pk}
    response = admin_api_client.post(url, data=data)
    assert response.status_code == 201

    old_node_url = reverse("service_node-detail", kwargs={"pk": full_service_hierarchy_controller.service_node.pk})
    old_node_address = full_service_hierarchy_controller.service_node.address
    new_node_url = reverse("service_node-detail", kwargs={"pk": response.data['id']})
    new_node_address = response.data['address']

    route_url = reverse("route-detail", kwargs={"pk": full_service_hierarchy_controller.route.pk})

    # Sanity, the new node should be there
    nodes = cds_nodes()
    assert len(nodes) == 2
    assert new_node_address in nodes
    assert old_node_address in nodes

    # Add tags to the new node
    response = admin_api_client.patch(new_node_url, {"tags": "tag1,tag2"})
    assert response.status_code == 200

    # This shouldn't change anything, both nodes should still appear
    nodes = cds_nodes()
    assert len(nodes) == 2
    assert old_node_address in nodes
    assert new_node_address in nodes

    # Now add a node_tag to the route
    response = admin_api_client.patch(route_url, {"node_tags": "tag1"})
    assert response.status_code == 200

    # The old node should be gone
    nodes = cds_nodes()
    assert len(nodes) == 1
    assert new_node_address in nodes

    # Undo it
    response = admin_api_client.patch(route_url, {"node_tags": ""})
    assert response.status_code == 200

    # The old node should be back
    nodes = cds_nodes()
    assert len(nodes) == 2
    assert old_node_address in nodes
    assert new_node_address in nodes

    # Add a tag to the route that doesn't match any nodes
    response = admin_api_client.patch(route_url, {"node_tags": "tag3"})
    assert response.status_code == 200

    # All nodes should be gone
    nodes = cds_nodes()
    assert len(nodes) == 0

    # Add tag2 to old node
    response = admin_api_client.patch(old_node_url, {"tags": "tag2"})
    assert response.status_code == 200

    # Add tag2 to the route
    response = admin_api_client.patch(route_url, {"node_tags": "tag2"})
    assert response.status_code == 200

    # Both nodes should be there - (new is tagged tag1,tag2... old is tagged tag2)
    nodes = cds_nodes()
    assert len(nodes) == 2
    assert old_node_address in nodes
    assert new_node_address in nodes


def get_lds_routes(admin_api_client):
    routes = {}
    url = reverse("lds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200
    filter = response.data['resources'][0]["filterChains"][0]["filters"][0]
    for route in filter["typedConfig"]["routeConfig"]["virtualHosts"][0]["routes"]:
        if "directResponse" in route or "redirect" in route:
            continue
        routes[route["match"]["prefix"]] = route["route"]["cluster"]
    return routes


def get_cds_clusters(admin_api_client):
    clusters = {}
    url = reverse("cds")
    response = admin_api_client.post(url, data={})
    assert response.status_code == 200
    for cluster in response.data['resources']:
        name = cluster['loadAssignment']["clusterName"]
        endpoints = cluster['loadAssignment']['endpoints'][0]['lbEndpoints']
        addresses = [x['endpoint']['address']['socketAddress']['address'] for x in endpoints]
        clusters[name] = addresses
    return clusters


@pytest.mark.django_db(transaction=True)
def test_xds_cluster_names(admin_api_client, service_cluster_eda, http_api_port_factory, randname):
    port = http_api_port_factory()
    service_port = "8000"

    route = AdditionalRoute.objects.create(
        name=randname("webhook"),
        http_port=port,
        service_cluster=service_cluster_eda,
        service_port=service_port,
        is_service_https=False,
        service_path="/eda-webhooks/",
        gateway_path="/eda-webhooks/",
        node_tags="",
    )

    service = ServiceAPIRoute.objects.create(
        name=randname("api"),
        http_port=port,
        service_cluster=service_cluster_eda,
        service_port=service_port,
        is_service_https=False,
        service_path="/api/eda/",
        api_slug="eda",
        node_tags="",
    )

    node_a = ServiceNode.objects.create(name=randname("eda_node"), service_cluster=service_cluster_eda, address="eda_a", tags="a")
    node_b = ServiceNode.objects.create(name=randname("eda_node"), service_cluster=service_cluster_eda, address="eda_b", tags="b")

    cluster_base_name = f"cluster-{service_cluster_eda.pk}-{service_port}-nodes:"

    # Check that routes with no tag both select the same cluster with all nodes
    routes = get_lds_routes(admin_api_client)
    clusters = get_cds_clusters(admin_api_client)
    assert routes["/api/eda/"] == routes["/eda-webhooks/"]
    assert set(clusters[cluster_base_name + "*"]) == set([node_a.address, node_b.address])
    assert len(clusters) == 1

    # Check that routes with unique tag combos create distinct clusters
    route.node_tags = "a"
    route.save()
    service.node_tags = "b"
    service.save()

    routes = get_lds_routes(admin_api_client)
    clusters = get_cds_clusters(admin_api_client)
    assert routes["/api/eda/"] == cluster_base_name + "b"
    assert routes["/eda-webhooks/"] == cluster_base_name + "a"
    assert set(clusters[cluster_base_name + "b"]) == set([node_b.address])
    assert set(clusters[cluster_base_name + "a"]) == set([node_a.address])
    assert len(clusters) == 2

    # Check that the order of the tags doesn't matter
    route.node_tags = "a,b"
    route.save()
    service.node_tags = "b,a"
    service.save()

    routes = get_lds_routes(admin_api_client)
    clusters = get_cds_clusters(admin_api_client)
    assert routes["/api/eda/"] == cluster_base_name + "a,b"
    assert routes["/eda-webhooks/"] == cluster_base_name + "a,b"
    assert routes["/api/eda/"] == routes["/eda-webhooks/"]
    assert set(clusters[cluster_base_name + "a,b"]) == set([node_a.address, node_b.address])
    assert len(clusters) == 1


def test_xds_secret_discover_service_trusted_cas(unauthenticated_api_client, ca_certificate):
    url = reverse("sds")
    response = unauthenticated_api_client.post(url, data={})
    assert response.status_code == 200
    assert response.data['resources'][0]['validationContext']['trustedCa']['inlineString'] == ca_certificate.pem_data


def test_xds_secret_discover_service_multiple_trusted_cas(unauthenticated_api_client, multiple_ca_certificates):
    url = reverse("sds")
    response = unauthenticated_api_client.post(url, data={})
    assert response.status_code == 200

    expected_certs = {cert.pem_data for cert in multiple_ca_certificates}
    response_certs = set(response.data['resources'][0]['validationContext']['trustedCa']['inlineString'].split())
    assert response_certs == expected_certs
