from cryptography.hazmat.backends import default_backend
from django.conf import settings

from aap_gateway_api.common.envoy import (
    CORS_FILTER,
    CORS_FILTER_TYPE,
    CORS_POLICY_TYPE,
    DOWNSTREAM_TLS_CONTEXT,
    EXT_AUTH_FILTER,
    EXT_AUTH_PER_ROUTE,
    EXT_AUTHZ_FILTER,
    HTTP_CONNECTION_MANAGER,
    HTTP_ROUTER,
    LUA_FILTER,
    OPENTELEMETRY_CONFIG,
    STDOUT_ACCESS_LOG,
)

SDS_SECRET_CONFIG_NAME = "validation_context_sds"

CORS_RESPONSE_HEADERS_TO_REMOVE = [
    "access-control-allow-origin",
    "access-control-allow-credentials",
    "access-control-allow-methods",
    "access-control-allow-headers",
    "access-control-expose-headers",
    "access-control-max-age",
    "access-control-allow-private-network",
]


def path_rewrite_filter():
    return {
        "name": "lua_path_rewrite",
        "typed_config": {
            "@type": LUA_FILTER,
            "source_codes": {"rewrite.lua": {"filename": settings.GATEWAY_PATH_REWRITE_SCRIPT_FILE}},
        },
    }


def external_auth_filter():
    return {
        "name": "envoy.filters.http.ext_authz",
        "typed_config": {
            "@type": EXT_AUTHZ_FILTER,
            "grpc_service": {
                "envoy_grpc": {"cluster_name": "gateway_control_plane"},
                "timeout": settings.GRPC_SERVER_AUTH_SERVICE_TIMEOUT,
            },
            "transport_api_version": "V3",
            "with_request_body": {
                # Subtract 8KiB max GRPC header length: https://grpc.io/docs/guides/metadata/#be-aware
                "max_request_bytes": settings.GRPC_SERVER_MAX_RECEIVE_MESSAGE_LENGTH - 8192,
                "allow_partial_message": True,
                "pack_as_bytes": True,
            },
            "status_on_error": {"code": "BadGateway"},
        },
    }


def cors_filter():
    return {
        "name": CORS_FILTER,
        "typed_config": {"@type": CORS_FILTER_TYPE},
    }


def http_router_filter():
    return {"name": "envoy.filters.http.router", "typed_config": {"@type": HTTP_ROUTER}}


def redirect_route(path, redirect_path):
    """Build an unauthenticated permanent Envoy path redirect.

    Redirects bypass external authentication to normalize request paths before
    authentication and routing. This follows the same pattern as the /up health
    check route.

    Args:
        path: Request path to match.
        redirect_path: Destination path for the redirect.
    """
    return {
        "match": {"path": path},
        "redirect": {"path_redirect": redirect_path, "response_code": "MOVED_PERMANENTLY"},
        "typed_per_filter_config": {EXT_AUTH_FILTER: {"@type": EXT_AUTH_PER_ROUTE, "disabled": True}},
    }


def network_manager_filter(http_filters=[], routes=[], cors_policy=None):
    virtual_host = {
        "name": "local_route",
        "domains": [
            "*",
        ],
        "routes": routes,
    }
    if cors_policy:
        virtual_host["typed_per_filter_config"] = {CORS_FILTER: {"@type": CORS_POLICY_TYPE, **cors_policy}}
        # The gateway policy is authoritative. Strip CORS headers that an
        # upstream service may have added so a disallowed origin cannot bypass
        # the gateway policy on a simple, non-preflight request.
        virtual_host["response_headers_to_remove"] = CORS_RESPONSE_HEADERS_TO_REMOVE
        # Envoy's CORS filter does not add Vary: Origin itself. Add it at the
        # virtual host so intermediate caches keep origin-specific responses
        # separate.
        virtual_host["response_headers_to_add"] = [
            {"header": {"key": "vary", "value": "Origin"}, "append_action": "APPEND_IF_EXISTS_OR_ADD"},
        ]

    return {
        "name": "envoy.filters.network.http_connection_manager",
        "typed_config": {
            "@type": HTTP_CONNECTION_MANAGER,
            "stat_prefix": "ingress_http",
            "upgrade_configs": [
                {"upgrade_type": "websocket"},
            ],
            "access_log": [
                {
                    "name": "envoy.access_loggers.stdout",
                    "typed_config": {"@type": STDOUT_ACCESS_LOG},
                },
            ],
            "http_filters": http_filters,
            "route_config": {
                "name": "local_route",
                "virtual_hosts": [virtual_host],
            },
            "tracing": {
                "provider": {
                    "name": "envoy.tracers.opentelemetry",
                    "typed_config": {
                        "@type": OPENTELEMETRY_CONFIG,
                        "grpc_service": {"envoy_grpc": {"cluster_name": "otel_collector"}},
                        "service_name": "gateway-envoy",
                    },
                }
            },
            "use_remote_address": True,
            "xff_num_trusted_hops": settings.XDS_XFF_NUM_TRUSTED_HOPS,
        },
    }


def transport_socket():
    transport_socket_config = {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": DOWNSTREAM_TLS_CONTEXT,
            "require_client_certificate": False,
            "common_tls_context": {
                "tls_certificates": [
                    {
                        "certificate_chain": {"filename": settings.GATEWAY_CERT_FILE},
                        "private_key": {"filename": settings.GATEWAY_KEY_FILE},
                    }
                ],
                "validation_context_sds_secret_config": {
                    "name": SDS_SECRET_CONFIG_NAME,
                    "sds_config": _rest_sds_config(),
                },
                "tls_params": {
                    "tls_minimum_protocol_version": settings.GATEWAY_TLS_MINIMUM_PROTOCOL_VERSION,
                    "tls_maximum_protocol_version": settings.GATEWAY_TLS_MAXIMUM_PROTOCOL_VERSION,
                },
            },
        },
    }

    backend = default_backend()
    if hasattr(backend, "_fips_enabled") and not backend._fips_enabled:
        # X25519MLKEM768 is a hybrid post-quantum curve (opt-in in Envoy 1.35+,
        # default in 1.40+). Clients supporting ML-KEM will use it; others fall
        # back to X25519 or P-256.
        # Order matters: curves are tried in preference order.
        # X25519MLKEM768/X25519 aren't FIPS compliant
        transport_socket_config["typed_config"]["common_tls_context"]["tls_params"]["ecdh_curves"] = [
            "X25519MLKEM768",
            "X25519",
            "P-256",
        ]

    return transport_socket_config


def _rest_sds_config() -> dict:
    return {
        "api_config_source": {
            "api_type": "REST",
            "transport_api_version": "V3",
            "cluster_names": settings.SDS_CLUSTER_NAMES,
            "refresh_delay": settings.SDS_REFRESH_DELAY_PROTOBUF_DURATION,
        }
    }
