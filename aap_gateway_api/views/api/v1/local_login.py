import json
import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ansible_base.authentication.views.ui_auth import generate_ui_auth_data
from ansible_base.lib.logging import log_auth_event
from ansible_base.lib.utils.requests import get_remote_host
from django.conf import settings
from django.contrib.auth import views
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import NotAcceptable
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.renderers import StaticHTMLRenderer
from rest_framework.response import Response
from social_core.exceptions import AuthException

logger = logging.getLogger('aap.gateway.views.local_login')


class LoggedLoginView(views.LoginView):
    # If the user is already logged in redirect them immediately
    redirect_authenticated_user = True

    @staticmethod
    def _add_next_parameter(url, next_url):
        """Preserve a validated return URL through an SSO provider handoff."""
        parsed_url = urlsplit(url)
        query = parse_qsl(parsed_url.query, keep_blank_values=True)
        query.append(('next', next_url))
        return urlunsplit(parsed_url._replace(query=urlencode(query)))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        next_url = self.get_redirect_url() or reverse('api_gateway_v1_root_view')
        auth_data = generate_ui_auth_data()

        context['next'] = next_url
        context['password_authenticators'] = auth_data['passwords']
        # The browsable API has historically supported the configured backend
        # chain even when no Authenticator database records exist. Keep that
        # password-login fallback unless DAB explicitly reports an SSO-only
        # configuration.
        context['show_password_login'] = bool(auth_data['passwords']) or not auth_data['ssos']
        context['sso_authenticators'] = [
            {
                **authenticator,
                'login_url': self._add_next_parameter(authenticator['login_url'], next_url),
            }
            for authenticator in auth_data['ssos']
        ]
        return context

    def get(self, request, *args, **kwargs):
        """Apply DRF-style content negotiation before rendering Django's login view.

        Django's LoginView does not negotiate the response format, while Gateway
        API endpoints return HTTP 406 when the client does not accept HTML.
        Preserve that API behavior for the browsable login page.
        """
        # The django.auth.contrib login form doesn't perform the content
        # negotiation we've come to expect from DRF; add in code to catch
        # situations where Accept != text/html (or */*) and reply with
        # an HTTP 406
        try:
            DefaultContentNegotiation().select_renderer(request, [StaticHTMLRenderer], 'html')
        except NotAcceptable:
            resp = Response(data=json.dumps({"details": "Unacceptable content type"}), status=status.HTTP_406_NOT_ACCEPTABLE)
            resp.accepted_renderer = StaticHTMLRenderer()
            resp.accepted_media_type = 'text/plain'
            resp.content_type = 'application/json'
            resp.renderer_context = {}
            return resp
        return super(LoggedLoginView, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        try:
            ret = super(LoggedLoginView, self).post(request, *args, **kwargs)
        except AuthException as e:
            # Log a warning when an exception occurs during login,
            # particularly when SYSTEM_USERNAME attempts to log in.
            logger.warning("Exception occurred during login.")
            raise PermissionDenied from e

        if request.user.is_authenticated:
            logger.info(f"User {self.request.user.username} logged in from {get_remote_host(request)}")
            return ret

        if 'username' in self.request.POST:
            username = self.request.POST.get('username')
            # Maybe we want to scale this in the future to support additional characters
            if not re.match('^[A-Za-z0-9@._-]+$', username):
                from base64 import b64encode

                username = f"(base64) {b64encode(username.encode('UTF-8'))}"
            logger.warning(f"Login failed for user {username} from {get_remote_host(request)}")
        ret.status_code = 401
        return ret


class LoggedLogoutView(views.LogoutView):
    success_url_allowed_hosts = settings.LOGOUT_ALLOWED_HOSTS
    # Override http_method_names to allow GET requests (Django 5.2+ defaults to POST only)
    http_method_names = ["get", "post", "options"]

    def get(self, request, *args, **kwargs):
        """Handle GET requests for logout (for backward compatibility)."""
        return self.post(request, *args, **kwargs)

    def get_success_url(self):
        url = super().get_success_url()
        if getattr(settings, 'API_ROOTS_REQUIRE_AUTHENTICATION', False) and url == reverse('api_root_view'):
            # The API root rejects anonymous requests when hardening is enabled,
            # so send logged-out users to the login page instead of a 401.
            return reverse('login')
        return url

    def dispatch(self, request, *args, **kwargs):
        original_user = getattr(request, 'user', None)
        ret = super().dispatch(request, *args, **kwargs)
        current_user = getattr(request, 'user', None)
        if (not current_user or not getattr(current_user, 'pk', True)) and current_user != original_user:
            log_auth_event(f"User {original_user.username} logged out.")
        return ret
