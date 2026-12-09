#!/bin/sh
# Smoke-test a freshly deployed backend against the handful of things this stack's
# upgrade could plausibly break, without needing credentials to prove the basics.
# Run it AFTER deploy-backend.sh's SSM restart has had ~30s to pull and boot.
#
# Usage: infra/scripts/smoke-test-backend.sh [BASE_URL]
#   BASE_URL defaults to https://api.cadence.bioinform.co.uk (pass http://localhost:8080
#   to drill against a local `docker compose up`).
#
# Optional env:
#   EXPECT_BUILD=1a2b3c4      also require /healthz to report exactly this build. It is
#                             the bare 7-char commit sha (deploy-backend.sh bakes the raw
#                             GIT_SHA; only the image TAG gets the "sha-" prefix), so pass
#                             the same value: EXPECT_BUILD=$(git rev-parse --short=7 HEAD)
#   SMOKE_TOKEN=...           adds one authenticated GET /v1/activities (the token travels
#                             to curl via stdin, never in argv or output).
#
# Exit code is 0 only if every check passed.
set -eu

BASE="${1:-https://api.cadence.bioinform.co.uk}"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
fails=0

req() { # req NAME curl-args... -> body saved to $TMP/body, status to $STATUS
	shift # the name is only a label; the rest are curl args (first arg must be a URL)
	STATUS=$(curl -sS -o "$TMP/body" -w '%{http_code}' --max-time 20 "$@" 2>/dev/null) || STATUS="000"
}

pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1"; fails=$((fails + 1)); }

echo "Smoke-testing $BASE"
printf '%s\n' "----------------------------------------"

# 1. App boots and reports its build (deploy-backend.sh bakes GIT_SHA into the image).
req healthz "$BASE/healthz"
if [ "$STATUS" != "200" ]; then
	fail "GET /healthz returned $STATUS (not 200) - backend not up yet, or crashed on boot"
elif ! grep -q '"status":"ok"' "$TMP/body"; then
	fail "GET /healthz did not report status ok: $(head -c 120 "$TMP/body")"
elif [ -n "${EXPECT_BUILD:-}" ] && ! grep -q "\"build\":\"$EXPECT_BUILD\"" "$TMP/body"; then
	fail "/healthz build is $(grep -o '"build":"[^"]*"' "$TMP/body"), not the expected $EXPECT_BUILD - the new image did not roll out"
else
	pass "healthz ok, build $(grep -o '"build":"[^"]*"' "$TMP/body" | head -1 | cut -d'"' -f4)"
fi

# 2. Generated OpenAPI still serves. This is a liveness check on springdoc 3.x (its docs
#    artifacts were renamed in this upgrade), NOT a build-freshness check: the on_duplicate
#    enum is generated from the Java OnDuplicate enum, which still contains REPLACE (the
#    400 happens at binding), so "replace" appearing in the docs is expected on new builds
#    too. For build freshness pass EXPECT_BUILD (check 1).
req schema "$BASE/schema"
if [ "$STATUS" != "200" ]; then
	fail "GET /schema (generated OpenAPI) returned $STATUS - springdoc 3.x artifact-name changes would show here"
elif ! grep -q '"openapi"' "$TMP/body" || ! grep -q '"on_duplicate"' "$TMP/body"; then
	fail "GET /schema answered but is not the OpenAPI document with on_duplicate: $(head -c 120 "$TMP/body")"
else
	pass "generated OpenAPI serves"
fi

# 3. The interactive docs page (path /schema/docs is set in application.yml). It answers
#    with a redirect to the UI's index.html, so follow it; 302-then-content is the pass shape.
req docs -L --max-redirs 3 "$BASE/schema/docs"
if [ "$STATUS" != "200" ] || ! grep -qi "swagger" "$TMP/body"; then
	fail "GET /schema/docs returned $STATUS without Swagger UI content"
else
	pass "Swagger UI page serves"
fi

# 4. Unauthenticated API still 401s with the {"error": ...} envelope, not a bare 403/500.
req unauth "$BASE/v1/activities"
if [ "$STATUS" != "401" ]; then
	fail "GET /v1/activities without a token returned $STATUS, expected 401"
elif ! grep -q '"error"' "$TMP/body"; then
	fail "GET /v1/activities 401 body has no error envelope: $(head -c 120 "$TMP/body")"
else
	pass "unauthenticated requests get the 401 error envelope"
fi

# 5. The MCP route is mounted and guarded. Before the Boot 4.2 / Spring AI 2.1 bump this
#    same unauthenticated POST answered 401, so 404/405 (route gone) or 5xx are regressions,
#    not "expected auth behaviour".
req mcp -X POST -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
	--data '{"jsonrpc":"2.0","id":1,"method":"initialize"}' "$BASE/mcp"
case "$STATUS" in
	401|403) pass "POST /mcp is mounted and rejects unauthenticated callers ($STATUS)" ;;
	*) fail "POST /mcp returned $STATUS, expected 401/403 - the MCP transport changed or died" ;;
esac

# 6. RFC 9728 protected-resource metadata, which MCP clients use to discover the auth server.
req prm "$BASE/.well-known/oauth-protected-resource"
if [ "$STATUS" != "200" ] || ! grep -q "mcp" "$TMP/body"; then
	fail "GET /.well-known/oauth-protected-resource returned $STATUS without an mcp resource entry"
else
	pass "MCP protected-resource discovery serves"
fi

# 7. Optional, with a token: the full read path (auth -> DB -> Jackson 3 snake_case JSON).
#    The marker is the paging KEYS, not any underscore: values (file names, cursors) can
#    contain underscores even after the keys go camelCase, so a stray "_" in a value must
#    not count as a pass. CursorPage always emits its paging fields, so require "has_more":
#    and reject "hasMore":. The token reaches curl through stdin so it is never visible in
#    process arguments (ps -ef on a shared runner).
if [ -n "${SMOKE_TOKEN:-}" ]; then
	printf 'Authorization: Bearer %s\n' "$SMOKE_TOKEN" | \
		curl -sS -o "$TMP/body" -w '%{http_code}' --max-time 20 -H @- "$BASE/v1/activities" > "$TMP/status" 2>/dev/null || true
	STATUS=$(cat "$TMP/status")
	if [ "$STATUS" != "200" ]; then
		fail "authenticated GET /v1/activities returned $STATUS, expected 200 (token may be expired)"
	elif grep -q '"hasMore"' "$TMP/body" || ! grep -q '"has_more":' "$TMP/body"; then
		fail "paging keys are not snake_case - Jackson 3 lost the PropertyNamingStrategies.SNAKE_CASE config"
	else
		pass "authenticated read path works and paging keys are snake_case"
	fi
fi

printf '%s\n' "----------------------------------------"
if [ "$fails" -eq 0 ]; then
	echo "All smoke checks passed."
else
	echo "$fails smoke check(s) FAILED."
	exit 1
fi
