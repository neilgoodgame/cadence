from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.http import HttpResponse
from oauth2_provider.views import AuthorizationView


class IssuerIdentifyingAuthorizationView(AuthorizationView):
    """Adds the RFC 9207 ``iss`` parameter to every redirect back to the client. The toolkit's own
    ``COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS`` setting only covers successful responses, but a
    server that advertises ``iss`` has to send it on errors too, and ChatGPT rejects the response
    otherwise. Mirrors the Java backend's ``IssuerIdentifyingResponseHandler``.
    """

    def redirect(self, redirect_to: str, application: Any) -> HttpResponse:
        parts = urlsplit(redirect_to)
        query = [*parse_qsl(parts.query, keep_blank_values=True), ("iss", settings.OAUTH_ISSUER)]
        return super().redirect(urlunsplit(parts._replace(query=urlencode(query))), application)
