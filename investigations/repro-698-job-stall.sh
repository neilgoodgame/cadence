#!/bin/sh
# Issue #698 repro harness (local profiling, never run against staging).
#
# Reproduces the STAGING overlap: a background threshold rebuild job runs for an athlete while
# the stream editor's Undo + reads hit the same database, and everything slows even though the
# host is nearly idle. Seeds a staging-shaped athlete in the local `db` container (one bike
# activity of MAIN one-second Record rows with an 889-row undoable heartrate patch, plus N
# background BIKE activities so the rebuild job actually takes time), then queues ONE
# threshold_rebuild_job and fires the backend restart so it resumes on startup (same
# dispatch->execute path an Apply uses). The measure step waits for the job to reach its long
# 'tss' phase and then fires the Undo + concurrent reads INTO the job's window, while a
# sampler dumps pg_stat_activity every ~0.25 s.
#
# The three suspects stay distinguishable in the samples:
#   - row-lock waits        -> wait_event_type=Lock rows (transactionid / tuple / relation)
#   - advisory-lock polling -> backends idle in transaction or absent while the app waits
#     (AthleteRebuildLock polls pg_try_advisory_lock + Thread.sleep(250ms); the wait is NOT
#     a Postgres Lock wait and never shows as one)
#   - pool starvation       -> FEWER busy backends than stalled requests (the wait happens
#     in Hikari, before any backend exists)
#
# Usage (from repo root):
#   investigations/repro-698-job-stall.sh seed <bgActivities> [recordsPerActivity]
#   investigations/repro-698-job-stall.sh measure
# Env overrides: DB_CONTAINER, NET, HELPER, API_HOST, MAIN (main activity length), STATE
set -eu

DB_CONTAINER="${DB_CONTAINER:-backend_java-db-1}"
NET="${NET:-backend_java_default}"
HELPER="${HELPER:-curlimages/curl:latest}"
API_HOST="${API_HOST:-http://backend:8080}"
STATE="${STATE:-/tmp/repro698.env}"
MAIN="${MAIN:-2000}"

http() { # http METHOD PATH [DATA]
	if [ "$#" -ge 3 ]; then
		docker run --rm --network "$NET" --add-host "host.docker.internal:host-gateway" \
			"$HELPER" -sS -m 180 -X "$1" -H "Authorization: Bearer $TOKEN" \
			-H 'Content-Type: application/json' -d "$3" "$API_HOST$2"
	else
		docker run --rm --network "$NET" --add-host "host.docker.internal:host-gateway" \
			"$HELPER" -sS -m 180 -w '%{http_code} %{time_total}\n' \
			-H "Authorization: Bearer $TOKEN" "$API_HOST$2"
	fi
}

sql() { docker exec -i "$DB_CONTAINER" psql -U cadence -d cadence_java -v ON_ERROR_STOP=1 -Atc "$1"; }

seed() {
	N="${1:-200}"
	RECS="${2:-1200}"
	if [ -f "$STATE" ]; then
		. "$STATE"
		USER_ID="${USER_ID:-$(sql "select u.id from users u where u.email = (select principal_name from oauth_authorization where access_token_value = '${TOKEN:-none}')")}"
		if [ -n "${TOKEN:-}" ] && [ -n "${USER_ID:-}" ] && [ "$(docker run --rm --network "$NET" "$HELPER" -sS -m 30 -o /dev/null -w '%{http_code}' \
			-H "Authorization: Bearer $TOKEN" "$API_HOST/v1/activities")" = "200" ]; then
			echo "Reusing the session user/token from $STATE (user $USER_ID)."
		else
			TOKEN=""
		fi
	fi
	if [ -z "${TOKEN:-}" ]; then
		EMAIL="repro698-$(date +%s)@example.com"
		echo "Registering $EMAIL ..."
		RESP=$(docker run --rm --network "$NET" "$HELPER" -sS -m 30 -X POST \
			-H 'Content-Type: application/json' \
			-d "{\"name\":\"Repro 698\",\"email\":\"$EMAIL\",\"password\":\"repro698-password-1\"}" \
			"$API_HOST/v1/auth/register")
		TOKEN=$(echo "$RESP" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')
		USER_ID=$(echo "$RESP" | sed -n 's/.*"id":"\(usr_[^"]*\)".*/\1/p')
		[ -n "$TOKEN" ] && [ -n "$USER_ID" ] || { echo "register failed: $RESP" >&2; exit 1; }
	fi

	echo "Seeding main activity ($MAIN records, 889-row patch) + $N background activities x $RECS records ..."
	# Idempotent: wipe any previous repro698 fixture, including any leftover job.
	sql "DELETE FROM threshold_rebuild_job WHERE id = 'trb_698';
DELETE FROM stream_patch WHERE activity_id LIKE 'act_698%';
DELETE FROM record WHERE activity_id LIKE 'act_698%';
DELETE FROM activity WHERE id LIKE 'act_698%';

INSERT INTO activity (id, athlete_id, sport, name, start_date, moving_time, distance_km)
SELECT 'act_698m', u.id, 'bike', 'Repro 698 main', TIMESTAMPTZ '2026-11-20T08:00:00Z', $MAIN, $MAIN*0.008
FROM users u WHERE u.id = '$USER_ID';

INSERT INTO activity (id, athlete_id, sport, name, start_date, moving_time, distance_km)
SELECT 'act_698_' || i, '$USER_ID', 'bike', 'Repro 698 bg ' || i,
       TIMESTAMPTZ '2026-11-20T08:00:00Z' - ((i % 150) || ' days')::interval, $RECS, $RECS*0.008
FROM generate_series(1, $N) AS i;

INSERT INTO record (activity_id, ts, t, power, heartrate, cadence, altitude, speed, distance_km)
SELECT a.id,
       (SELECT start_date FROM activity WHERE id = a.id) + (r.t || ' seconds')::interval, r.t,
       210 + (r.t * 7919 % 60),
       CASE WHEN a.id = 'act_698m' AND r.t >= 1000 AND r.t < 1889
            THEN 130 + (r.t * 104729 % 30) + 40
            ELSE 130 + (r.t * 104729 % 30) END,
       85 + (r.t % 13 % 10), 40.0 + (r.t % 37) * 0.5, 8.0 + (r.t % 23) * 0.05, r.t * 0.008
FROM activity a JOIN generate_series(0, $RECS - 1) AS r(t) ON a.id LIKE 'act\_698\_%'
UNION ALL
SELECT 'act_698m', TIMESTAMPTZ '2026-11-20T08:00:00Z' + (r.t || ' seconds')::interval, r.t,
       210 + (r.t * 7919 % 60),
       CASE WHEN r.t >= 1000 AND r.t < 1889 THEN 130 + (r.t * 104729 % 30) + 40
            ELSE 130 + (r.t * 104729 % 30) END,
       85 + (r.t % 13 % 10), 40.0 + (r.t % 37) * 0.5, 8.0 + (r.t % 23) * 0.05, r.t * 0.008
FROM generate_series(0, $MAIN - 1) AS r(t);

INSERT INTO stream_patch (id, activity_id, field, mode, exclude_from_hr_metrics,
                          segments, previous_values, created_at)
VALUES ('pat_698', 'act_698m', 'heartrate', 'interpolate', false,
        '[[1000, 1888]]',
        (SELECT jsonb_object_agg(t::text, 130 + (t * 104729 % 30))
         FROM generate_series(1000, 1888) AS t),
        now());

INSERT INTO threshold_rebuild_job (id, athlete_id, activity_id, fields, from_date, status)
VALUES ('trb_698', '$USER_ID', 'act_698m', '[\"ftp\", \"critical_run_power\", \"threshold_pace\"]',
        DATE '2026-06-20', 'queued');"
	printf 'TOKEN=%s\nUSER_ID=%s\nACTIVITY_ID=act_698m\nPATCH_ID=pat_698\n' "$TOKEN" "$USER_ID" > "$STATE"
	echo "Seeded. Undo will change 889 rows; job trb_698 is QUEUED (fires on the next backend restart)."
	echo "Sanity: main patch target min(heartrate) over t1000..1888 should be > 169:"
	sql "SELECT min(heartrate), count(*) FROM record WHERE activity_id='act_698m' AND t >= 1000 AND t < 1889;"
}

trigger_job() {
	echo "Restarting backend to fire the queued job (resume-on-startup) ..."
	docker compose -f backend_java/docker-compose.yml restart backend > /dev/null
	echo "Waiting for the job to enter its 'tss' phase (that is the ~minutes-long one) ..."
	for i in $(seq 1 120); do
		JOB=$(sql "SELECT status || ' ' || coalesce(phase,'-') || ' ' || processed_items || '/' || coalesce(total_items::text,'-') FROM threshold_rebuild_job WHERE id='trb_698'")
		case "$JOB" in
		processing\ tss*) echo "Job in tss phase: $JOB"; return 0;;
		ready*|failed*) echo "Job already finished before we could overlap it: $JOB"; return 1;;
		esac
		sleep 1
	done
	echo "Job never reached tss within 120 s: $JOB"; return 1
}

sample() { # sample <secs> [pg-uri] - attach-only mode, safe against staging: one read-only query
	# loop, no seeds. Use through the SSM tunnel (RUNBOOK §5):
	#   sample 180 "postgres://cadence:PW@localhost:15432/cadence"
	# Then do a live Apply in the editor, watch the job start (second terminal, or leave this
	# running and read the file after): the answer is in the wait_event columns.
	# Classification:
	#   wait_event_type=Lock (transactionid/tuple/relation) -> row-lock contention
	#   backends idle-in-transaction + ClientRead while requests stall -> app-side waiting
	#   (Hikari queue or the 250 ms advisory-poll); correlate backend COUNT vs request count.
	SECS="${1:-120}"
	URI="${2:-}"
	OUT="${SAMPLES:-/tmp/repro698-pga-staging.csv}"
	: > "$OUT"
	echo "sampling $SECS s into $OUT (Ctrl-C to stop)"
	END=$(( $(date +%s) + SECS ))
	while [ "$(date +%s)" -lt "$END" ]; do
		if [ -n "$URI" ]; then
			psql "$URI" -Atc "SELECT now() AT TIME ZONE 'utc', count(*) FILTER (WHERE state='active'), count(*) FILTER (WHERE state='idle in transaction'), count(*) FILTER (WHERE wait_event_type='Lock'), coalesce(string_agg(left(regexp_replace(query, E'[
\r]+',' ','g'),70) || '[' || coalesce(wait_event_type,'-') || ':' || coalesce(wait_event,'-') || ']', ' ;; ') ,'') FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND (query ILIKE '%record%' OR query ILIKE '%activity%' OR query ILIKE '%threshold%' OR query ILIKE '%lock%' OR state <> 'idle')" >> "$OUT" 2>&1
		else
			docker exec "$DB_CONTAINER" psql -U cadence -d cadence_java -Atc \
				"SELECT now() AT TIME ZONE 'utc', count(*) FILTER (WHERE state='active'), count(*) FILTER (WHERE wait_event_type='Lock'), coalesce(string_agg(left(regexp_replace(query, E'[
\r]+',' ','g'),70) || '[' || coalesce(wait_event_type,'-') || ':' || coalesce(wait_event,'-') || ']', ' ;; '),'') FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'" >> "$OUT" 2>&1
		fi
		sleep 0.25
	done
}

measure() {
	. "$STATE"
	SAMPLES="${SAMPLES:-/tmp/repro698-pga.csv}"
	echo "== sampling pg_stat_activity ~4x/s from the host into $SAMPLES =="
	: > "$SAMPLES"
	sampler() { # one line per sample: wall time, then every backend as pid|state|wait|query
		while :; do
			printf '%s ' "$(date +%T.%3N)" >> "$SAMPLES"
			docker exec "$DB_CONTAINER" psql -U cadence -d cadence_java -Atc \
				"SELECT coalesce(string_agg(pid || '|' || coalesce(state,'?') || '|' || coalesce(wait_event_type,'-') || '.' || coalesce(wait_event,'-') || '|' || left(regexp_replace(query, E'[\n\r]+', ' ', 'g'), 80), ' ;; '), '(no backends)' ) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()" >> "$SAMPLES" 2>&1
			sleep 0.25
		done
	}
	sampler &
	SAMPLER_PID=$!
	stop_sampler() { kill "$SAMPLER_PID" 2>/dev/null || true; wait "$SAMPLER_PID" 2>/dev/null || true; }
	echo "== concurrent window: reads fired, then the Undo, into the job's tss phase =="
	START=$(date +%s%N)
	http GET "/v1/activities/$ACTIVITY_ID" > /tmp/repro698-read-detail.txt 2>&1 &
	http GET "/v1/activities/$ACTIVITY_ID/streams?resolution=high" > /tmp/repro698-read-streams.txt 2>&1 &
	http GET "/v1/activities/$ACTIVITY_ID/streams/patches" > /tmp/repro698-read-patches.txt 2>&1 &
	http GET "/v1/athletes/$USER_ID/threshold-suggestions" > /tmp/repro698-read-suggest.txt 2>&1 &
	sleep 0.5
	http POST "/v1/activities/$ACTIVITY_ID/streams/unpatch" '{"patch_id":"'"$PATCH_ID"'"}' \
		> /tmp/repro698-unpatch.txt 2>&1
	MS=$(( ($(date +%s%N) - START) / 1000000 ))
	echo "unpatch window: ${MS} ms -> $(tail -1 /tmp/repro698-unpatch.txt | head -c 300)"
	wait
	echo "reads (http_code seconds): detail=$(tail -1 /tmp/repro698-read-detail.txt) streams=$(tail -1 /tmp/repro698-read-streams.txt) patches=$(tail -1 /tmp/repro698-read-patches.txt) suggest=$(tail -1 /tmp/repro698-read-suggest.txt)"
	sleep 8
	stop_sampler
	echo "== undo correctness: min hr over the restored seconds should be back to 130..159 =="
	sql "SELECT min(heartrate), max(heartrate) FROM record WHERE activity_id='act_698m' AND t >= 1000 AND t < 1889;"
	echo "samples: $(wc -l < "$SAMPLES") lines"
}

case "${1:-}" in
	seed)    shift; seed "$@";;
	trigger) trigger_job;;
	sample)  shift; sample "$@";;
	measure) measure;;
	*) echo "usage: $0 seed <bgActivities> [recsPerActivity] | trigger | sample <secs> [pg-uri] | measure" >&2; exit 2;;
esac
