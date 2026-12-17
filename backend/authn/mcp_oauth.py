"""Shared constants/policy for the MCP server's OAuth2 client, used by Claude.ai/Claude Desktop's
remote-connector flow - a genuine third-party grant, unlike ``oauth_utils.py``'s first-party
client (which is trusted and bypasses the authorize/consent dance entirely via the password
grant), so this one is a real ``authorization-code`` Application with PKCE and consent required.

The Application row itself is seeded by a data migration
(``authn/migrations/0001_seed_mcp_oauth_application.py``), not created lazily here like the
first-party client is: nothing in oauth2-toolkit's stock ``AuthorizationView``/``TokenView`` calls
back into project code to create a client on demand - they look Applications up directly from the
database by ``client_id``, so the row has to already exist before the first real request.

The redirect URI is Anthropic's documented constant for hosted Claude surfaces (web/Desktop/
mobile/Cowork), not derived from CORS config - Claude is never same-origin with this API. No
Dynamic Client Registration is implemented or needed: per Anthropic's own docs
(claude.com/docs/connectors/building/authentication), a user adding this as a custom connector
pastes this client's id/secret into Claude's "Add custom connector -> Advanced settings" alongside
the server URL - a fully self-service path with no registration_endpoint required. Mirrors the
Java backend's ``McpClientConfig`` exactly in spirit (see ``backend_java/.../McpClientConfig.java``
and ``docs/mcp-oauth.md``).

``coach`` is deliberately excluded from this client's requested/default scope for now - whether an
AI assistant should be able to act on a coach's behalf against a shared athlete's data is a real
product question, left for a later phase. (django-oauth-toolkit has no per-Application scope
allowlist without an add-on, so this isn't enforced at the Application level - only by what's
actually requested/granted at authorize time.)

Each AI coach also gets an Application of its own, created with it in Preferences
(``accounts.delegation.create_virtual_coach``). That is how ChatGPT connects; it only uses its
fixed redirect URI with servers that implement RFC 9207 - see ``authn/authorize_views.py``.
"""

import secrets
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from accounts.models import User

MCP_CLIENT_ID = "cadence-mcp"

# Anthropic's documented OAuth callback for hosted Claude surfaces - not environment-specific.
MCP_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"

# OpenAI's documented stable OAuth callback for servers that return ``iss``.
CHATGPT_REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect"

COACH_CLIENT_ID_PREFIX = "cadence-coach-"


def issue_coach_client(coach: "User") -> tuple[Any, str]:
    """Creates ``coach``'s own OAuth client, which only ``coach`` can authorize (see
    ``authn/authorize_views.py``) and which is deleted with it. The returned secret is only ever
    available here - the toolkit stores just its hash. Mirrors Java's ``CoachOAuthClientService``."""
    # Imported here: settings.py imports this module, before the app registry is ready.
    from oauth2_provider.models import get_application_model

    Application = get_application_model()
    secret = secrets.token_hex(32)
    application = Application.objects.create(
        user=coach,
        name=coach.name,
        client_id=COACH_CLIENT_ID_PREFIX + secrets.token_hex(8),
        client_secret=secret,
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=f"{CHATGPT_REDIRECT_URI} {MCP_REDIRECT_URI}",
        skip_authorization=False,
    )
    return application, secret


def pkce_required(client_id: str) -> bool:
    """Per-client PKCE policy for OAUTH2_PROVIDER["PKCE_REQUIRED"] - preserves the first-party
    client's existing no-PKCE behavior (see settings.py's comment on why) while requiring it
    strictly for the MCP clients, since Claude and ChatGPT both always send PKCE (confirmed in
    Anthropic's and OpenAI's docs)."""
    return client_id == MCP_CLIENT_ID or client_id.startswith(COACH_CLIENT_ID_PREFIX)
