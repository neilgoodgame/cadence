"""Issue #619: the scope table itself. backend_java's RestScopePolicyTest asserts the same rows."""

import pytest

from core.scope_policy import required_scopes


@pytest.mark.parametrize(
    ("method", "path", "any_of"),
    [
        # reads: the umbrella read scope, or the group's own write scope
        ("GET", "/v1/activities", "activities:read|activities:write"),
        ("GET", "/v1/gear/bikes", "activities:read|gear:write"),
        ("GET", "/v1/workouts/wkt_1", "activities:read|workouts:write"),
        ("GET", "/v1/garmin/workout-links", "activities:read|workouts:write"),
        ("GET", "/v1/scheduled-workouts", "activities:read|calendar:write"),
        ("HEAD", "/v1/calendar", "activities:read|activities:write"),
        # POSTs that only compute, and activity comments (read-gated), are reads
        ("POST", "/v1/activities/act_1/splits", "activities:read|activities:write"),
        ("POST", "/v1/races/rac_1/splits", "activities:read|activities:write"),
        ("POST", "/v1/activities/act_1/streams/repair-proposal", "activities:read|activities:write"),
        ("POST", "/v1/activities/act_1/comments", "activities:read|activities:write"),
        ("DELETE", "/v1/activities/act_1/comments/cmt_1", "activities:read|activities:write"),
        # writes by group
        ("POST", "/v1/activities", "activities:write"),
        ("POST", "/v1/activities/act_1/streams/patch", "activities:write"),
        ("PATCH", "/v1/athletes/usr_1", "activities:write"),
        ("POST", "/v1/athletes/usr_1/threshold-exclusions", "activities:write"),
        ("PUT", "/v1/garmin/connection", "activities:write"),
        ("POST", "/v1/webhooks", "activities:write"),
        ("POST", "/v1/export", "activities:write"),
        ("DELETE", "/v1/tags/tag_1", "activities:write"),
        ("POST", "/v1/workouts", "workouts:write"),
        ("POST", "/v1/workout-folders", "workouts:write"),
        ("POST", "/v1/garmin/workout-ops", "workouts:write"),
        ("POST", "/v1/scheduled-workouts", "calendar:write"),
        ("PATCH", "/v1/gear/shoes/sho_1", "gear:write"),
        ("POST", "/v1/gear/shoe-catalog", "gear:write"),
        # roster: coach for every method
        ("GET", "/v1/shares", "coach"),
        ("POST", "/v1/shares/virtual-coach", "coach"),
        ("GET", "/v1/coach/athletes", "coach"),
        # segment-aware prefixes and patterns
        ("POST", "/v1/workouts-x", "activities:write"),
        ("POST", "/v1/gearbox", "activities:write"),
        ("POST", "/v1/activities/act_1/splits/x", "activities:write"),
        ("DELETE", "/v1/activities/act_1/comments", "activities:write"),
        ("POST", "/v1/races/rac_1/comments", "activities:write"),
    ],
)
def test_required_scopes(method, path, any_of):
    assert required_scopes(method, path) == tuple(any_of.split("|"))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/me"),
        ("GET", "/v1/me/contexts"),
        ("POST", "/v1/auth/tokens"),
        ("POST", "/v1/auth/jwt"),
        ("DELETE", "/v1/auth/tokens/pat_1"),
        ("PATCH", "/v1/admin/users/usr_1"),
        ("GET", "/v1/public/races/rac_1"),
        ("POST", "/mcp"),
        ("GET", "/healthz"),
        ("POST", "/oauth/token"),
        ("OPTIONS", "/v1/activities"),
        ("OPTIONS", "/v1/shares"),
    ],
)
def test_unscoped(method, path):
    assert required_scopes(method, path) is None


def test_openapi_declares_each_operations_scopes():
    """openapi.yaml must say what the code enforces: every operation that needs scopes lists exactly
    the alternatives core.scope_policy gives it (as oauth2 and bearerAuth pairs)."""
    import re
    from pathlib import Path

    import yaml

    spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "openapi.yaml").read_text())
    mismatches = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in {"get", "post", "put", "patch", "delete", "head", "options"}:
                continue
            expected = required_scopes(method, re.sub(r"\{[^}]+\}", "x0", path))
            declared = operation.get("security")
            if expected is None:
                if declared not in (None, []):
                    mismatches.append(f"{method.upper()} {path}: declares {declared}, needs none")
                continue
            want = [entry for s in expected for entry in ({"oauth2": [s]}, {"bearerAuth": [s]})]
            if declared != want:
                mismatches.append(f"{method.upper()} {path}: declares {declared}, needs {list(expected)}")
    assert mismatches == []
