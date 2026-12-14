#!/bin/sh
# Issue #687 repro harness (local profiling, never run against staging).
#
# Seeds a staging-shaped activity into the local `db` container (one bike activity of
# N=7200 one-second Record rows plus ONE active heartrate StreamPatch whose undo
# restores `patch_len` rows - staging's Undo changed 889), then times
# POST /v1/activities/{id}/streams/unpatch through a helper container on the compose
# network, with Postgres statement logging on so the per-row UPDATE round-trips can be
# counted and every slow statement's duration read.
#
# Single-variable runs (each reseeds first):
#   repro-687-unpatch.sh seed 7200 889 && repro-687-unpatch.sh measure solo
#   repro-687-unpatch.sh seed 7200 5   && repro-687-unpatch.sh measure solo
#   repro-687-unpatch.sh seed 7200 889 && repro-687-unpatch.sh measure concurrent
# The 889-vs-5 pair isolates the per-row write cost (the saveAll suspect) from the
# activity-wide recompute (which runs over the whole stream either way); the
# concurrent run asks whether read slowness reproduces without staging's constraints.
#
# Usage (from repo root): investigations/repro-687-unpatch.sh <seed|measure> [args]
# Env overrides: DB_CONTAINER, BACKEND_CONTAINER, NET, HELPER (curl image), API_HOST
# Warning: STATE caches a live bearer token as plaintext under /tmp (local dev token
# only - this harness never runs against staging). Delete the file when done.
set -eu

DB_CONTAINER="${DB_CONTAINER:-backend_java-db-1}"
BACKEND_CONTAINER="${BACKEND_CONTAINER:-backend_java-backend-1}"
NET="${NET:-backend_java_default}"
HELPER="${HELPER:-curlimages/curl:latest}"
API_HOST="${API_HOST:-http://backend:8080}"   # compose service name, resolves on NET
STATE="${STATE:-/tmp/repro687.env}"

http() { # http METHOD PATH [DATA] - from a helper container on the compose network
	if [ "$#" -ge 3 ]; then
		docker run --rm --network "$NET" --add-host "host.docker.internal:host-gateway" \
			"$HELPER" -sS -m 120 -X "$1" -H "Authorization: Bearer $TOKEN" \
			-H 'Content-Type: application/json' -d "$3" "$API_HOST$2"
	else
		docker run --rm --network "$NET" --add-host "host.docker.internal:host-gateway" \
			"$HELPER" -sS -m 120 -H "Authorization: Bearer $TOKEN" "$API_HOST$2"
	fi
}

sql() { docker exec -i "$DB_CONTAINER" psql -U cadence -d cadence_java -v ON_ERROR_STOP=1 -Atc "$1"; }

seed() {
	N="${1:-7200}"
	PATCH_LEN="${2:-889}"
	# One throwaway user for the whole session (registration is rate-limited per address).
	if [ -f "$STATE" ]; then
		. "$STATE"
		USER_ID="${USER_ID:-$(docker exec "$DB_CONTAINER" psql -U cadence -d cadence_java -Atc "select u.id from users u where u.email = (select principal_name from oauth_authorization where access_token_value = '${TOKEN:-none}')")}"
		if [ -n "${TOKEN:-}" ] && [ -n "${USER_ID:-}" ] && [ "$(docker run --rm --network "$NET" "$HELPER" -sS -m 30 -o /dev/null -w '%{http_code}' \
			-H "Authorization: Bearer $TOKEN" "$API_HOST/v1/activities")" = "200" ]; then
			echo "Reusing the session user/token from $STATE (user $USER_ID)."
		else
			TOKEN=""
		fi
	fi
	if [ -z "${TOKEN:-}" ]; then
		EMAIL="repro687-$(date +%s)@example.com"
		echo "Registering $EMAIL ..."
		RESP=$(docker run --rm --network "$NET" "$HELPER" -sS -m 30 -X POST \
			-H 'Content-Type: application/json' \
			-d "{\"name\":\"Repro 687\",\"email\":\"$EMAIL\",\"password\":\"repro687-password-1\"}" \
			"$API_HOST/v1/auth/register")
		TOKEN=$(echo "$RESP" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')
		USER_ID=$(echo "$RESP" | sed -n 's/.*"id":"\(usr_[^"]*\)".*/\1/p')
		[ -n "$TOKEN" ] && [ -n "$USER_ID" ] || { echo "register failed: $RESP" >&2; exit 1; }
		printf 'TOKEN=%s\nUSER_ID=%s\nACTIVITY_ID=act_repro687\nPATCH_ID=pat_repro687\n' "$TOKEN" "$USER_ID" > "$STATE"
	fi

	echo "Seeding $N records + a $PATCH_LEN-row patch ..."
	sql "DELETE FROM stream_patch WHERE activity_id LIKE 'act_repro687%';
DELETE FROM record WHERE activity_id LIKE 'act_repro687%';
DELETE FROM activity WHERE id LIKE 'act_repro687%';
INSERT INTO activity (id, athlete_id, sport, name, start_date, moving_time, distance_km)
SELECT 'act_repro687', u.id, 'bike', 'Repro 687', TIMESTAMPTZ '2026-11-20T08:00:00Z', $N, $N*0.008
FROM users u WHERE u.id = '$USER_ID';
INSERT INTO record (activity_id, ts, t, power, heartrate, cadence, altitude, speed, distance_km)
SELECT 'act_repro687', TIMESTAMPTZ '2026-11-20T08:00:00Z' + (t || ' seconds')::interval, t,
       210 + (t * 7919 % 60),
       CASE WHEN t >= 1000 AND t < 1000 + $PATCH_LEN
            THEN 130 + (t * 104729 % 30) + 40
            ELSE 130 + (t * 104729 % 30) END,
       85 + (t * 13 % 10), 40.0 + (t % 37) * 0.5, 8.0 + (t % 23) * 0.05, t * 0.008
FROM generate_series(0, $N - 1) AS t;
INSERT INTO stream_patch (id, activity_id, field, mode, exclude_from_hr_metrics,
                          segments, previous_values, created_at)
VALUES ('pat_repro687', 'act_repro687', 'heartrate', 'interpolate', false,
        '[[1000, $((999 + PATCH_LEN))]]',
        (SELECT jsonb_object_agg(t::text, 130 + (t * 104729 % 30))
         FROM generate_series(1000, $((999 + PATCH_LEN))) AS t),
        now());"
	printf 'TOKEN=%s\nUSER_ID=%s\nACTIVITY_ID=act_repro687\nPATCH_ID=pat_repro687\n' "$TOKEN" "$USER_ID" > "$STATE"
	echo "Seeded: $N records, patch pat_repro687 ($PATCH_LEN rows)."
	echo "Undo will change every patched row (stored values differ from previous_values by +40)."
}

measure() {
	MODE="${1:-solo}"
	. "$STATE"
	echo "== warm cache with one authorized read (the harness sends the bearer token) =="
	http GET "/v1/activities/$ACTIVITY_ID" > /dev/null
	sql "ALTER SYSTEM SET log_min_duration_statement = '0'" > /dev/null
	sql "SELECT pg_reload_conf()" > /dev/null
	sleep 1
	echo "== $(date -u +%FT%T%z) measure: unpatch ($MODE) =="
	if [ "$MODE" = "concurrent" ]; then
		( http GET "/v1/activities/$ACTIVITY_ID" > /tmp/repro687-read-detail.txt 2>&1; \
		  echo "activity detail: $(wc -c < /tmp/repro687-read-detail.txt) bytes" ) &
		( http GET "/v1/activities/$ACTIVITY_ID/streams?resolution=high" > /tmp/repro687-read-streams.txt 2>&1; \
		  echo "streams: $(wc -c < /tmp/repro687-read-streams.txt) bytes" ) &
		( http GET "/v1/activities/$ACTIVITY_ID/streams/patches" > /tmp/repro687-read-patches.txt 2>&1; \
		  echo "patches list: $(wc -c < /tmp/repro687-read-patches.txt) bytes" ) &
		sleep 0.5
		START=$(date +%s%N)
		http POST "/v1/activities/$ACTIVITY_ID/streams/unpatch" '{"patch_id":"'"$PATCH_ID"'"}' \
			> /tmp/repro687-unpatch.txt 2>&1
		MS=$(( ($(date +%s%N) - START) / 1000000 ))
		echo "unpatch: ${MS} ms -> $(cat /tmp/repro687-unpatch.txt)"
		wait
	else
		START=$(date +%s%N)
		http POST "/v1/activities/$ACTIVITY_ID/streams/unpatch" '{"patch_id":"'"$PATCH_ID"'"}' \
			> /tmp/repro687-unpatch.txt 2>&1
		MS=$(( ($(date +%s%N) - START) / 1000000 ))
		echo "unpatch: ${MS} ms -> $(cat /tmp/repro687-unpatch.txt)"
	fi
	sleep 1
	sql "ALTER SYSTEM SET log_min_duration_statement = DEFAULT" > /dev/null
	sql "SELECT pg_reload_conf()" > /dev/null
	echo "== db side of the same window =="
	docker logs --since "$LOG_SINCE" "$DB_CONTAINER" 2>&1 | \
		awk '/duration:/{n++; if ($2+0 >= 50) print}' | sort -t: -k2 -rn | head -15
	docker logs --since "$LOG_SINCE" "$DB_CONTAINER" 2>&1 | grep -c 'UPDATE record ' || true
}

case "${1:-}" in
	seed)   shift; seed "$@";;
	# LOG_SINCE must be captured before the run window starts (docker logs --since).
	measure) shift; LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ); measure "${1:-solo}";;
	*) echo "usage: $0 seed [rows [patch_len]] | measure [solo|concurrent]" >&2; exit 2;;
esac
