"""Issue #619: which OAuth scopes a REST request needs - the one central rule.

Mirrors backend_java's RestScopePolicy; keep the two tables identical.

- Writes need their resource group's write scope (``WRITE_GROUPS``); any other ``/v1/`` path is
  athlete/activity data, group ``activities:write``.
- Reads (GET, HEAD, OPTIONS, and the few POSTs in ``READ_ONLY_POSTS`` that compute without
  writing) accept ``activities:read`` - the umbrella "read my training data" scope MCP read tools
  also use - or the group's own write scope. The repo's own scripts mint a ``workouts:write``- or
  ``gear:write``-only token and read before they write, and a scope that may change a group can't
  reasonably be refused a look at it.
- Roster (``/v1/shares``, ``/v1/coach``) needs ``coach`` for every method.
- Unscoped (``UNSCOPED_PREFIXES``): identity, token minting (which runs its own subset-of-caller
  check), admin (gated by the admin flag) and public routes - and everything outside ``/v1/``,
  including ``/mcp``, whose tools check scopes themselves.
"""

ACTIVITIES_READ = "activities:read"
ACTIVITIES_WRITE = "activities:write"
WORKOUTS_WRITE = "workouts:write"
CALENDAR_WRITE = "calendar:write"
GEAR_WRITE = "gear:write"
COACH = "coach"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

UNSCOPED_PREFIXES = ("/v1/me", "/v1/auth", "/v1/admin", "/v1/public")
COACH_PREFIXES = ("/v1/shares", "/v1/coach")
# POSTs that only compute and return (each view checks read access only). "*" is one path segment.
READ_ONLY_POSTS = ("/v1/activities/*/splits", "/v1/races/*/splits", "/v1/activities/*/streams/repair-proposal")
# Most specific first; unlisted /v1/ paths fall to activities:write.
WRITE_GROUPS = (
    ("/v1/garmin/workout-ops", WORKOUTS_WRITE),
    ("/v1/garmin/workout-links", WORKOUTS_WRITE),
    ("/v1/workouts", WORKOUTS_WRITE),
    ("/v1/workout-folders", WORKOUTS_WRITE),
    ("/v1/scheduled-workouts", CALENDAR_WRITE),
    ("/v1/gear", GEAR_WRITE),
)


def _matches(path: str, prefix: str) -> bool:
    """Segment-aware: /v1/workouts matches /v1/workouts/x, not /v1/workouts-x."""
    return path == prefix or path.startswith(prefix + "/")


def _segments_match(path: str, pattern: str) -> bool:
    actual, expected = path.split("/"), pattern.split("/")
    return len(actual) == len(expected) and all(e in ("*", a) for a, e in zip(actual, expected, strict=True))


def _group_write_scope(path: str) -> str:
    for prefix, scope in WRITE_GROUPS:
        if _matches(path, prefix):
            return scope
    return ACTIVITIES_WRITE


def required_scopes(method: str, path: str) -> tuple[str, ...] | None:
    """Scopes any one of which satisfies this request, or None when it needs no scope."""
    if not path.startswith("/v1/") or any(_matches(path, p) for p in UNSCOPED_PREFIXES):
        return None
    if any(_matches(path, p) for p in COACH_PREFIXES):
        return (COACH,)
    group_write = _group_write_scope(path)
    method = method.upper()
    read = method in SAFE_METHODS or (method == "POST" and any(_segments_match(path, p) for p in READ_ONLY_POSTS))
    return (ACTIVITIES_READ, group_write) if read else (group_write,)


def describe(scopes: tuple[str, ...]) -> str:
    """The same wording as Java's Requirement.describe: 'a' or 'b' scope."""
    return "'" + "' or '".join(scopes) + "' scope"
