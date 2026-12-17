"""Issue #619: a sweep over the real URL table. For every REST route that needs a scope, a token
holding every scope except that one gets 403 from HasRequiredScope - which runs before the view
body, so placeholder path ids are fine. A new view is covered automatically. Mirrors backend_java's
RestScopeEnforcementIntegrationTest."""

import re

from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework.test import APIClient

from accounts.models import User
from authn.oauth_utils import issue_token_pair
from core.scope_policy import describe, required_scopes

ALL = ["activities:read", "activities:write", "workouts:write", "calendar:write", "coach", "gear:write"]
METHODS = ("get", "post", "put", "patch", "delete")


def _routes(patterns=None, prefix=""):
    for entry in patterns if patterns is not None else get_resolver().url_patterns:
        route = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from _routes(entry.url_patterns, route)
        elif isinstance(entry, URLPattern):
            view_class = getattr(entry.callback, "cls", None) or getattr(entry.callback, "view_class", None)
            if view_class is None:
                continue
            path = "/" + re.sub(r"<[^>]+>", "x0", route).lstrip("^").rstrip("$")
            for method in METHODS:
                if hasattr(view_class, method):
                    yield method.upper(), path


class ScopeEnforcementTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="scope-sweep-619@example.cc", password="x", name="Sweep")
        self._clients: dict[str, APIClient] = {}

    def _client(self, scopes):
        access_token, _ = issue_token_pair(self.athlete, scope=" ".join(scopes))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client

    def _without(self, any_of):
        """A client holding every scope except the ones that would satisfy any_of."""
        key = ",".join(any_of)
        if key not in self._clients:
            self._clients[key] = self._client([s for s in ALL if s not in any_of])
        return self._clients[key]

    def test_every_scoped_route_refuses_a_token_missing_its_scope(self):
        checked, leaks = [], []
        for method, path in sorted(set(_routes())):
            scopes = required_scopes(method, path)
            if scopes is None:
                continue
            response = getattr(self._without(scopes), method.lower())(path, {}, format="json")
            checked.append(f"{method} {path}")
            if response.status_code != 403 or describe(scopes) not in response.content.decode():
                leaks.append(f"{method} {path} -> {response.status_code}")
        self.assertGreater(len(checked), 150, "routes swept")
        self.assertEqual(leaks, [], "routes that did not refuse a token missing their scope")

    def test_a_read_only_token_reads_but_cannot_write(self):
        client = self._client(["activities:read"])
        self.assertEqual(client.get("/v1/activities").status_code, 200)
        self.assertEqual(client.post("/v1/tags", {"name": "scope-619-tag"}, format="json").status_code, 403)

    def test_a_group_write_scope_also_reads_its_own_group(self):
        client = self._client(["workouts:write"])
        self.assertEqual(client.get("/v1/workouts").status_code, 200)
        self.assertEqual(client.get("/v1/activities").status_code, 403)

    def test_identity_routes_need_no_scope(self):
        client = self._client(["gear:write"])
        self.assertEqual(client.get("/v1/me").status_code, 200)
        self.assertEqual(client.get("/v1/activities").status_code, 403)
