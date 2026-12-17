import base64
import datetime
import hashlib
from typing import cast
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.test import Client, TestCase
from django.utils import timezone
from oauth2_provider.models import get_application_model, get_grant_model
from rest_framework.test import APIClient

from accounts.models import User, UserRelationship
from authn.jwt_utils import decode_jwt, mint_jwt
from authn.mcp_oauth import CHATGPT_REDIRECT_URI, MCP_CLIENT_ID, MCP_REDIRECT_URI, pkce_required
from authn.oauth_utils import FIRST_PARTY_APPLICATION_NAME, issue_token_pair
from core.permissions import user_may_read, user_may_write


def _bearer_client(user, scope="activities:read activities:write workouts:write calendar:write coach gear:write"):
    access_token, _ = issue_token_pair(user, scope=scope)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


class JwksViewTests(TestCase):
    def test_jwks_is_public_and_round_trips_with_minted_tokens(self):
        response = APIClient().get("/.well-known/jwks.json")
        self.assertEqual(response.status_code, 200)
        keys = response.json()["keys"]
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0]["kty"], "RSA")
        self.assertEqual(keys[0]["alg"], "RS256")

        token, claims = mint_jwt(sub="usr_test", athlete_id="usr_test", scopes=["activities:read"], expires_in=60)
        decoded = decode_jwt(token)
        self.assertEqual(decoded["sub"], claims["sub"])


class CreateJwtViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="s3cret-pass", name="Athlete")
        self.coach = User.objects.create_user(email="coach@example.cc", password="s3cret-pass", name="Coach")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="s3cret-pass", name="Outsider")

    def test_requires_authentication(self):
        response = APIClient().post("/v1/auth/jwt", {}, format="json")
        self.assertEqual(response.status_code, 401)

    def test_defaults_to_self_with_read_scope(self):
        response = _bearer_client(self.athlete).post("/v1/auth/jwt", {}, format="json")
        self.assertEqual(response.status_code, 201)
        claims = response.json()["claims"]
        self.assertEqual(claims["sub"], self.athlete.id)
        self.assertEqual(claims["athlete_id"], self.athlete.id)
        self.assertEqual(claims["scope"], "activities:read")

    def test_expires_in_above_max_is_rejected(self):
        response = _bearer_client(self.athlete).post("/v1/auth/jwt", {"expires_in": 999999}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_scopes_must_be_subset_of_callers_own_scopes(self):
        narrow_client = _bearer_client(self.athlete, scope="activities:read")
        response = narrow_client.post("/v1/auth/jwt", {"scopes": ["activities:write"]}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_outsider_cannot_mint_jwt_for_athlete_without_relationship(self):
        response = _bearer_client(self.outsider).post("/v1/auth/jwt", {"athlete_id": self.athlete.id}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_active_viewer_can_mint_read_only_jwt(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.coach,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        response = _bearer_client(self.coach).post(
            "/v1/auth/jwt", {"athlete_id": self.athlete.id, "scopes": ["activities:read"]}, format="json"
        )
        self.assertEqual(response.status_code, 201)

    def test_active_viewer_cannot_mint_write_jwt(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.coach,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        response = _bearer_client(self.coach).post(
            "/v1/auth/jwt", {"athlete_id": self.athlete.id, "scopes": ["calendar:write"]}, format="json"
        )
        self.assertEqual(response.status_code, 403)

    def test_active_coach_can_mint_write_jwt(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.coach,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        response = _bearer_client(self.coach).post(
            "/v1/auth/jwt", {"athlete_id": self.athlete.id, "scopes": ["calendar:write"]}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["claims"]["sub"], self.coach.id)
        self.assertEqual(response.json()["claims"]["athlete_id"], self.athlete.id)

    def test_pending_relationship_does_not_grant_access(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.coach,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_PENDING,
        )
        response = _bearer_client(self.coach).post("/v1/auth/jwt", {"athlete_id": self.athlete.id}, format="json")
        self.assertEqual(response.status_code, 403)


class DelegationPermissionMatrixTests(TestCase):
    """Direct unit tests of core.permissions' read/write rules per relationship state."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.other = User.objects.create_user(email="other@example.cc", password="x", name="Other")

    def test_self_may_read_and_write_own_data(self):
        self.assertTrue(user_may_read(self.athlete.id, self.athlete.id))
        self.assertTrue(user_may_write(self.athlete.id, self.athlete.id))

    def test_no_relationship_denies_read_and_write(self):
        self.assertFalse(user_may_read(self.other.id, self.athlete.id))
        self.assertFalse(user_may_write(self.other.id, self.athlete.id))

    def test_active_viewer_may_read_not_write(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.other,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        self.assertTrue(user_may_read(self.other.id, self.athlete.id))
        self.assertFalse(user_may_write(self.other.id, self.athlete.id))

    def test_active_coach_may_read_and_write(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.other,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        self.assertTrue(user_may_read(self.other.id, self.athlete.id))
        self.assertTrue(user_may_write(self.other.id, self.athlete.id))

    def test_pending_coach_may_neither_read_nor_write(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.other,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_PENDING,
        )
        self.assertFalse(user_may_read(self.other.id, self.athlete.id))
        self.assertFalse(user_may_write(self.other.id, self.athlete.id))


class OAuthTokenEndpointTests(TestCase):
    """Exercises the real /oauth/token view (both grant types from openapi.yaml),
    as opposed to the issue_token_pair() ORM bypass used elsewhere for speed.
    """

    def setUp(self):
        self.user = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        Application = get_application_model()
        self.application = Application.objects.create(
            name="third-party-test-client",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.cc/callback",
            client_id="test-client-id",
            client_secret="test-client-secret",
        )

    def _create_grant(self, scope="activities:read"):
        Grant = get_grant_model()
        return Grant.objects.create(
            user=self.user,
            application=self.application,
            code="test-authorization-code",
            expires=timezone.now() + datetime.timedelta(minutes=5),
            redirect_uri="https://example.cc/callback",
            scope=scope,
        )

    def test_authorization_code_grant_issues_prefixed_tokens(self):
        self._create_grant()
        response = Client().post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": "test-authorization-code",
                "redirect_uri": "https://example.cc/callback",
                "client_id": "test-client-id",
                "client_secret": "test-client-secret",
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["access_token"].startswith("cad_at_"))
        self.assertTrue(data["refresh_token"].startswith("cad_rt_"))
        self.assertEqual(data["token_type"], "Bearer")

    def test_refresh_token_grant_rotates_and_reissues_prefixed_tokens(self):
        self._create_grant()
        issued = (
            Client()
            .post(
                "/oauth/token",
                {
                    "grant_type": "authorization_code",
                    "code": "test-authorization-code",
                    "redirect_uri": "https://example.cc/callback",
                    "client_id": "test-client-id",
                    "client_secret": "test-client-secret",
                },
            )
            .json()
        )

        response = Client().post(
            "/oauth/token",
            {
                "grant_type": "refresh_token",
                "refresh_token": issued["refresh_token"],
                "client_id": "test-client-id",
                "client_secret": "test-client-secret",
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["access_token"].startswith("cad_at_"))
        self.assertNotEqual(data["access_token"], issued["access_token"])
        self.assertTrue(data["refresh_token"].startswith("cad_rt_"))

    def test_invalid_client_secret_is_rejected(self):
        self._create_grant()
        response = Client().post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": "test-authorization-code",
                "redirect_uri": "https://example.cc/callback",
                "client_id": "test-client-id",
                "client_secret": "wrong-secret",
            },
        )
        self.assertEqual(response.status_code, 401)


class McpOAuthClientTests(TestCase):
    """Django equivalent of the Java backend's OAuthClientConfigTest: regression guard on the
    two OAuth clients' configuration. cadence-mcp itself is seeded by
    authn/migrations/0001_seed_mcp_oauth_application.py, so this only asserts on what that
    migration (and settings.py's PKCE wiring) actually produced - it doesn't create the client.
    """

    def test_mcp_client_requires_pkce_and_consent_with_correct_redirect_uri(self):
        Application = get_application_model()
        app = Application.objects.get(client_id=MCP_CLIENT_ID)
        self.assertEqual(app.client_type, Application.CLIENT_CONFIDENTIAL)
        self.assertEqual(app.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE)
        self.assertEqual(app.redirect_uris, MCP_REDIRECT_URI)
        self.assertFalse(app.skip_authorization)
        self.assertTrue(pkce_required(app.client_id))

    def test_offline_access_scope_is_registered(self):
        # Not Cadence-meaningful on its own - advertising it is what makes Claude auto-request a
        # refresh token. django-oauth-toolkit has no per-Application scope allowlist without an
        # add-on, so this is global rather than cadence-mcp-specific (see authn/mcp_oauth.py);
        # "coach" being excluded from what cadence-mcp actually requests/is granted is enforced
        # by what Claude requests at authorize time, not by config checkable here.
        scopes = cast("dict[str, str]", settings.OAUTH2_PROVIDER["SCOPES"])
        self.assertIn("offline_access", scopes)

    def test_first_party_client_still_has_no_pkce_requirement(self):
        # First-party client is created lazily (see oauth_utils.py) - issue a token pair once to
        # guarantee it exists, the same way real login/registration would.
        user = User.objects.create_user(email="pkce-regression@example.cc", password="x", name="Regression")
        issue_token_pair(user)
        Application = get_application_model()
        first_party = Application.objects.get(name=FIRST_PARTY_APPLICATION_NAME)
        self.assertFalse(pkce_required(first_party.client_id))
        self.assertEqual(first_party.authorization_grant_type, Application.GRANT_PASSWORD)


class CoachOAuthClientFlowTests(TestCase):
    """The authorization-code flow as ChatGPT runs it, against the client created
    with an AI coach. Mirrors the Java backend's CoachOAuthClientFlowIntegrationTest: every redirect back, success or error, must carry ``iss``.
    """

    VERIFIER = "chatgpt-flow-verifier-0123456789-0123456789-0123456789"
    STATE = "st&te +/=1"

    def setUp(self):
        self.athlete = User.objects.create_user(email="coach-oauth-flow@example.cc", password="x", name="Athlete")
        self.created = (
            _bearer_client(self.athlete)
            .post("/v1/shares/virtual-coach", {"name": "ChatGPT", "scopes": ["activities:read"]}, format="json")
            .json()
        )
        self.oauth_client = self.created["oauth_client"]
        self.client.force_login(User.objects.get(email=self.created["email"]))
        digest = hashlib.sha256(self.VERIFIER.encode()).digest()
        self.params = {
            "response_type": "code",
            "client_id": self.oauth_client["client_id"],
            "redirect_uri": CHATGPT_REDIRECT_URI,
            "scope": "activities:read offline_access",
            "state": self.STATE,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "resource": f"{settings.OAUTH_ISSUER}/mcp",
        }

    def _callback_params(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(CHATGPT_REDIRECT_URI + "?"))
        params = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(params["iss"], [settings.OAUTH_ISSUER])
        self.assertEqual(params["state"], [self.STATE])
        return params

    def test_client_requires_pkce_and_consent(self):
        app = get_application_model().objects.get(client_id=self.oauth_client["client_id"])
        self.assertEqual(app.redirect_uris.split(), [CHATGPT_REDIRECT_URI, MCP_REDIRECT_URI])
        self.assertNotEqual(app.client_secret, self.oauth_client["client_secret"])
        self.assertFalse(app.skip_authorization)
        self.assertTrue(pkce_required(app.client_id))

    def test_approving_issues_a_code_that_exchanges_for_a_refreshable_token(self):
        self.assertEqual(self.client.get("/oauth/authorize/", self.params).status_code, 200)
        params = self._callback_params(self.client.post("/oauth/authorize/", {**self.params, "allow": "Authorize"}))
        response = self.client.post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": params["code"][0],
                "redirect_uri": CHATGPT_REDIRECT_URI,
                "code_verifier": self.VERIFIER,
                **self.oauth_client,
                "resource": f"{settings.OAUTH_ISSUER}/mcp",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("refresh_token", response.json())
        # The token is bound to the ``resource`` ChatGPT sent, so check /mcp still accepts it.
        mcp_response = self.client.post(
            "/mcp",
            data=(
                '{"jsonrpc":"2.0","method":"initialize","id":1,"params":{"protocolVersion":"2025-06-18",'
                '"capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'
            ),
            content_type="application/json",
            headers={
                "Authorization": f"Bearer {response.json()['access_token']}",
                "Accept": "application/json, text/event-stream",
                # The toolkit compares the token's resource with the request's own URL.
                "Host": urlsplit(settings.OAUTH_ISSUER).netloc,
            },
        )
        self.assertEqual(mcp_response.status_code, 200, mcp_response.content)

    def test_denying_consent_still_identifies_the_issuer(self):
        params = self._callback_params(self.client.post("/oauth/authorize/", self.params))
        self.assertEqual(params["error"], ["access_denied"])

    def test_an_invalid_scope_error_still_identifies_the_issuer(self):
        params = self._callback_params(self.client.get("/oauth/authorize/", {**self.params, "scope": "nonsense"}))
        self.assertEqual(params["error"], ["invalid_scope"])

    def test_an_unregistered_redirect_uri_is_never_redirected_to(self):
        bad = {**self.params, "redirect_uri": "https://chatgpt.com.evil.example/callback"}
        self.assertEqual(self.client.get("/oauth/authorize/", bad).status_code, 400)

    def test_anyone_but_the_coach_is_refused(self):
        self.client.force_login(self.athlete)
        shown = self._callback_params(self.client.get("/oauth/authorize/", self.params))
        approved = self._callback_params(self.client.post("/oauth/authorize/", {**self.params, "allow": "Authorize"}))
        for params in (shown, approved):
            self.assertEqual(params["error"], ["access_denied"])
            self.assertNotIn("code", params)

    def test_a_signed_out_visitor_is_sent_to_log_in(self):
        self.client.logout()
        response = self.client.get("/oauth/authorize/", self.params)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/oauth/login/"))

    def test_removing_the_coach_removes_its_client(self):
        _bearer_client(self.athlete).delete(f"/v1/shares/{self.created['share']['id']}")
        self.assertFalse(get_application_model().objects.filter(client_id=self.oauth_client["client_id"]).exists())


class DiscoveryEndpointTests(TestCase):
    """RFC 8414 / RFC 9728 discovery documents must be publicly fetchable per both specs."""

    def test_authorization_server_metadata_is_public(self):
        response = Client().get("/.well-known/oauth-authorization-server")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["issuer"], settings.OAUTH_ISSUER)
        self.assertEqual(data["authorization_endpoint"], f"{settings.OAUTH_ISSUER}/oauth/authorize/")
        self.assertEqual(data["token_endpoint"], f"{settings.OAUTH_ISSUER}/oauth/token")
        self.assertEqual(data["code_challenge_methods_supported"], ["S256"])
        self.assertIs(data["authorization_response_iss_parameter_supported"], True)

    def test_protected_resource_metadata_is_public(self):
        response = Client().get("/.well-known/oauth-protected-resource")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["resource"], f"{settings.OAUTH_ISSUER}/mcp")
        self.assertEqual(data["authorization_servers"], [settings.OAUTH_ISSUER])


class McpAuthChallengeTests(TestCase):
    """Regression guard mirroring the Java backend's McpSecurityTest: an unauthenticated /mcp
    request must carry the MCP-specific WWW-Authenticate discovery header, while every other
    endpoint's 401 behavior stays exactly as it was before the MCP work.
    """

    def test_unauthenticated_mcp_request_gets_discovery_header(self):
        response = Client().post(
            "/mcp",
            data='{"jsonrpc":"2.0","method":"initialize","id":1,"params":{}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response["WWW-Authenticate"],
            f'Bearer resource_metadata="{settings.OAUTH_ISSUER}/.well-known/oauth-protected-resource"',
        )

    def test_unauthenticated_rest_request_gets_no_discovery_header(self):
        response = APIClient().post("/v1/auth/jwt", {}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("resource_metadata", response["WWW-Authenticate"])
