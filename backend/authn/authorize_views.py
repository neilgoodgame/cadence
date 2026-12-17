from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_application_model
from oauth2_provider.views import AuthorizationView
from oauthlib.oauth2 import AccessDeniedError


class CadenceAuthorizationView(AuthorizationView):
    """The toolkit's authorize view, plus two rules shared with the Java backend.

    - Only an AI coach itself may authorize its own client (Java's
      ``CoachClientAuthenticationProvider``). A browser session is reused silently, so without this,
      connecting while signed in as yourself would connect the assistant as you.
    - Every redirect back to the client carries the RFC 9207 ``iss`` parameter (Java's
      ``IssuerIdentifyingResponseHandler``). The toolkit's own
      ``COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS`` setting only covers successful responses, but a
      server that advertises ``iss`` has to send it on errors too, and ChatGPT rejects the response
      otherwise.
    """

    def validate_authorization_request(self, request: HttpRequest) -> tuple[Any, dict[str, Any]]:
        scopes, credentials = super().validate_authorization_request(request)
        self._require_own_coach_client(request, credentials)
        return scopes, credentials

    def create_authorization_response(
        self, request: HttpRequest, scopes: str, credentials: dict[str, Any], allow: bool
    ) -> tuple[Any, Any, Any, Any]:
        # The consent form posts client_id back, so it has to be checked again here.
        self._require_own_coach_client(request, credentials)
        return super().create_authorization_response(request, scopes, credentials, allow)

    @staticmethod
    def _require_own_coach_client(request: HttpRequest, credentials: dict[str, Any]) -> None:
        if not request.user.is_authenticated:
            return
        application = get_application_model().objects.get(client_id=credentials["client_id"])
        if application.user_id is not None and application.user_id != request.user.pk:
            raise OAuthToolkitError(
                error=AccessDeniedError(
                    description="You are signed in to Cadence with a different account. "
                    "Use a private window and sign in as the AI coach.",
                    state=credentials.get("state"),
                ),
                redirect_uri=credentials["redirect_uri"],
            )

    def redirect(self, redirect_to: str, application: Any) -> HttpResponse:
        parts = urlsplit(redirect_to)
        query = [*parse_qsl(parts.query, keep_blank_values=True), ("iss", settings.OAUTH_ISSUER)]
        return super().redirect(urlunsplit(parts._replace(query=urlencode(query))), application)
