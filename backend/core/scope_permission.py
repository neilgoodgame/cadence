"""Issue #619: the DRF permission class enforcing core.scope_policy.

Lives apart from core.permissions on purpose: DRF imports every DEFAULT_PERMISSION_CLASSES entry
while rest_framework.views itself is still initialising, so this module must not import
rest_framework.views (core.permissions does, for its annotations).
"""

import logging
from typing import TYPE_CHECKING, Any

from rest_framework.permissions import BasePermission

from core.auth_context import get_request_scopes
from core.scope_policy import describe, required_scopes

if TYPE_CHECKING:
    from rest_framework.request import Request

logger = logging.getLogger(__name__)


class HasRequiredScope(BasePermission):
    """The token's scopes must cover the request. A project-wide default permission class; only
    views opting out of authentication altogether (AllowAny public routes) replace it.
    Unauthenticated requests are left to IsAuthenticated (401, not 403)."""

    message = "This action requires a scope the token was not granted."

    def has_permission(self, request: "Request", view: Any) -> bool:
        if not (request.user and request.user.is_authenticated):
            return True
        scopes = required_scopes(request.method or "GET", request.path)
        if scopes is None or not get_request_scopes(request).isdisjoint(scopes):
            return True
        logger.info(
            "scope_denied credential=%s method=%s path=%s required=%s",
            type(request.auth).__name__,
            request.method,
            request.path,
            list(scopes),
        )
        self.message = f"This action requires the {describe(scopes)}."
        return False
