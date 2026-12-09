import hashlib
import json
import logging
import re
from urllib.parse import urlsplit

from django.core.cache import cache
from django.db import connection
from django.db.models import F, Max, Prefetch, Window
from django.db.models.functions import RowNumber
from envoy.config.cluster.v3.cluster_pb2 import Cluster
from envoy.config.listener.v3.listener_pb2 import Listener
from envoy.service.discovery.v3.discovery_pb2 import DiscoveryResponse
from google.protobuf import symbol_database
from google.protobuf.any_pb2 import Any
from google.protobuf.json_format import MessageToDict, ParseDict
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from aap_gateway_api.models import HTTPPort, Route
from aap_gateway_api.models.service_cluster import ServiceCluster
from aap_gateway_api.models.service_type import DefaultServiceType

# These modules must be imported so their protobuf message types get registered
# with symbol_database.Default().pool.  Without this, ParseDict() will fail to
# resolve the @type URLs embedded in the xDS resources Envoy expects.
# isort: off
from envoy.extensions.transport_sockets.tls.v3 import tls_pb2  # noqa: F401
from envoy.extensions.filters.http.router.v3 import router_pb2  # noqa: F401
from envoy.extensions.filters.http.lua.v3 import lua_pb2  # noqa: F401
from envoy.extensions.filters.http.cors.v3 import cors_pb2  # noqa: F401
from envoy.extensions.access_loggers.stream.v3 import stream_pb2  # noqa: F401
from envoy.extensions.filters.http.ext_authz.v3 import ext_authz_pb2  # noqa: F401
from envoy.extensions.filters.network.http_connection_manager.v3 import http_connection_manager_pb2  # noqa: F401
from envoy.extensions.retry.host.previous_hosts.v3 import previous_hosts_pb2  # noqa: F401
from envoy.service.secret.v3 import sds_pb2, sds_pb2_grpc  # noqa: F401
from envoy.extensions.transport_sockets.tls.v3.secret_pb2 import Secret
from aap_gateway_api.models.ca_certificate import CACertificate
from aap_gateway_api.utils.xds_configs import SDS_SECRET_CONFIG_NAME
from aap_gateway_api.utils.cors import build_cors_policy
from drf_spectacular.utils import extend_schema

# isort: on

logger = logging.getLogger("aap_gateway_api.views.api.envoy.rest_control_plane")

XDS_CACHE_KEY_CDS = "xds:cds"
# "xds:lds" holds the unversioned response shape that older Gateway releases
# read during a rolling upgrade or after a rollback. Never change the value
# format under that key; fingerprinted entries live under a new key so old and
# new pods cannot read each other's entries.
XDS_CACHE_KEY_LDS = "xds:lds"
XDS_CACHE_KEY_LDS_V2 = "xds:lds:v2"
XDS_LDS_CACHE_KEYS = (XDS_CACHE_KEY_LDS, XDS_CACHE_KEY_LDS_V2)
# Older releases can only invalidate "xds:lds", so a port or route change they
# commit during a rolling upgrade would leave the fingerprinted entry behind.
# Bound that window with a TTL instead of adding a port lookup on every hit.
XDS_LDS_CACHE_TIMEOUT = 60
XDS_CACHE_KEY_SDS = "xds:sds"

_LOGGED_PATH_MAX_LENGTH = 200
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# ---------------------------------------------------------------------------
# Envoy xDS REST control plane views
#
# These views implement the Envoy REST-JSON variant of the xDS discovery
# protocol.  Envoy POSTs a DiscoveryRequest and expects a DiscoveryResponse
# back.  There are three resource types served here:
#
#   CDS (Cluster Discovery Service)  - upstream cluster definitions
#   LDS (Listener Discovery Service) - listener + filter-chain definitions
#   SDS (Secret Discovery Service)   - TLS certificates / CA bundles
#
# None of these endpoints require authentication because they are only meant
# to be reached by Envoy over its control-plane cluster (gRPC ADS, or the REST
# cluster in its bootstrap), never through a listener.  Every listener denies
# the xDS namespace, and XDSView additionally rejects percent-encoded spellings
# that Envoy's prefix matching does not catch.
#
# Responses are cached and invalidated by model signals (see
# aap_gateway_api/signals/xds_cache.py) so that each Envoy xDS poll does not
# trigger a full DB rebuild.
# ---------------------------------------------------------------------------


def invalidate_xds_cache(*keys):
    """Delete one or more xDS cache keys."""
    cache.delete_many(keys)


def _cors_policy_fingerprint(cors_policy):
    """Return a stable fingerprint for the CORS policy in a cached listener.

    xDS cache entries live in Redis with no expiry, and a rolling restart can
    let the outgoing pod repopulate an entry after the new pod clears it. A
    settings-file or operator ``extra_settings`` change must still take effect,
    so the cached listener records the policy it was built with and is rebuilt
    when the current policy no longer matches.
    """
    return hashlib.sha256(json.dumps(cors_policy, sort_keys=True).encode()).hexdigest()


def _request_path_was_percent_encoded(request):
    """Return True when the raw request target differs from the decoded path.

    WSGI servers decode reserved characters such as ``%2F`` and ``%3A`` when
    building ``PATH_INFO``, while Envoy does not decode them when matching
    listener routes. A request like ``/v3%2Fdiscovery:listeners`` therefore
    misses the listener's xDS deny route but still resolves to an xDS view
    here. Envoy always sends the canonical spelling, so a mismatch means the
    request was crafted to bypass the listener.
    """
    raw_uri = request.META.get("RAW_URI") or request.META.get("REQUEST_URI")
    if not raw_uri:
        return False
    return urlsplit(raw_uri).path != request.path


def _sanitize_for_log(value):
    """Escape control characters and bound the length of user-controlled log data."""
    if not value:
        return ""
    text = _CONTROL_CHAR_RE.sub(lambda match: repr(match.group())[1:-1], str(value))
    if len(text) > _LOGGED_PATH_MAX_LENGTH:
        text = f"{text[:_LOGGED_PATH_MAX_LENGTH]}..."
    return text


@extend_schema(exclude=True)
class XDSView(APIView):
    authentication_classes = []
    permission_classes = []

    def initial(self, request, *args, **kwargs):
        if _request_path_was_percent_encoded(request):
            raw_uri = request.META.get("RAW_URI") or request.META.get("REQUEST_URI")
            logger.warning("Rejecting percent-encoded xDS path: %s", _sanitize_for_log(raw_uri))
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def get_qs(self, request, model_class, name_field):
        if connection.vendor == "microsoft":
            # SQL Server doesn't support PostgreSQL's DISTINCT ON. Select the
            # first row per resource name with a portable window function.
            qs = (
                model_class.objects.annotate(
                    _resource_name_row=Window(
                        expression=RowNumber(),
                        partition_by=[F(name_field)],
                        order_by=F("pk").asc(),
                    )
                )
                .filter(_resource_name_row=1)
                .order_by(name_field, "pk")
            )
        else:
            # Keep DISTINCT ON on PostgreSQL, with a primary-key tie-breaker
            # so the selected resource is deterministic.
            qs = model_class.objects.order_by(name_field, "pk").distinct(name_field)

        if names := request.POST.get("resource_names"):
            if len(names) == 1 and names[0] == "*":
                return qs
            qs = qs.filter(**{f"{name_field}__in": names})

        return qs

    def get_xds_response(self, resource_type, resources):
        """Wrap a list of resource dicts into a protobuf DiscoveryResponse."""
        response = DiscoveryResponse()
        for resource in resources:
            c = resource_type()
            ParseDict(resource, c, descriptor_pool=symbol_database.Default().pool)

            a = Any()
            a.Pack(c)

            response.resources.append(a)

        return MessageToDict(response)


class ClusterDiscoverServiceView(XDSView):
    """CDS -- returns an Envoy Cluster definition for every Route."""

    def post(self, request, format=None):
        cached = cache.get(XDS_CACHE_KEY_CDS)
        if cached is not None:
            logger.debug("CDS cache hit")
            return Response(cached)

        routes = list(
            self.get_qs(request, Route, "envoy_cluster_name")
            .select_related('service_cluster')
            .prefetch_related('service_cluster__nodes', 'service_cluster__service_type')
        )

        # Pre-compute the maximum per-route request_timeout_seconds for each
        # ServiceCluster in a single query.  We stash the result as the
        # _max_route_timeout attribute so that
        # ServiceCluster.get_effective_health_check_timeout_seconds() can use
        # it instead of issuing a per-cluster aggregate (N+1).
        cluster_ids = {r.service_cluster_id for r in routes}
        max_timeouts = dict(ServiceCluster.objects.filter(pk__in=cluster_ids).annotate(_max=Max('routes__request_timeout_seconds')).values_list('pk', '_max'))
        for route in routes:
            route.service_cluster._max_route_timeout = max_timeouts.get(route.service_cluster_id)

        clusters = [x.get_xds_cluster_config() for x in routes]
        response_data = self.get_xds_response(Cluster, clusters)
        # Only cache if we have resources; empty responses during bootstrap should not be cached
        if clusters:
            cache.set(XDS_CACHE_KEY_CDS, response_data)
        return Response(response_data)


class ListenerDiscoverServiceView(XDSView):
    """LDS -- returns an Envoy Listener for every HTTPPort."""

    authentication_classes = []
    permission_classes = []

    def post(self, request, format=None):
        cors_policy = build_cors_policy()
        cors_fingerprint = _cors_policy_fingerprint(cors_policy)

        cached = cache.get(XDS_CACHE_KEY_LDS_V2)
        if isinstance(cached, dict) and cached.get("fingerprint") == cors_fingerprint:
            return Response(cached["data"])

        ports = self.get_qs(request, HTTPPort, "envoy_listener_name").prefetch_related(
            Prefetch('routes', queryset=Route.objects.select_related('service_cluster__service_type').order_by('order')),
            'routes__service_cluster__nodes',
        )

        gw_cluster_name = None
        sc = ServiceCluster.objects.filter(service_type__name=DefaultServiceType.GATEWAY.value).first()
        if sc:
            gw_route = Route.objects.filter(service_cluster=sc).first()
            if gw_route:
                gw_cluster_name = gw_route.envoy_cluster_name

        listeners = [x.get_xds_listener_config(gateway_cluster_name=gw_cluster_name, cors_policy=cors_policy) for x in ports]

        response_data = self.get_xds_response(Listener, listeners)
        # Only cache if we have resources; empty responses during bootstrap should not be cached
        if listeners:
            cache.set(
                XDS_CACHE_KEY_LDS_V2,
                {"fingerprint": cors_fingerprint, "data": response_data},
                timeout=XDS_LDS_CACHE_TIMEOUT,
            )
        return Response(response_data)


class SecretDiscoverServiceView(XDSView):
    """SDS -- returns a single Secret containing all trusted CA certificates."""

    # No authentication by design -- only reachable from Envoy over its control-plane cluster.
    authentication_classes = []
    permission_classes = []

    def post(self, request, format=None):
        cached = cache.get(XDS_CACHE_KEY_SDS)
        if cached is not None:
            return Response(cached)

        secret_resource = self._collect_db_ca_certs()
        response_data = self.get_xds_response(Secret, [secret_resource])
        cache.set(XDS_CACHE_KEY_SDS, response_data)
        return Response(response_data)

    def _collect_db_ca_certs(self) -> dict:
        pem_blocks = [(cert.pem_data or "").strip() for cert in CACertificate.objects.all()]
        pem_blocks = [p for p in pem_blocks if p]
        secret = {"name": SDS_SECRET_CONFIG_NAME, "validation_context": {}}
        if pem_blocks:
            secret["validation_context"]["trusted_ca"] = {"inline_string": "\n".join(pem_blocks)}
        return secret
