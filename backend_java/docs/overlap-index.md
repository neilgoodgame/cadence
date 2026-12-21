# Deploying the activity overlap index (#712)

Deploy the migration before the query. Spring Boot uses Flyway V117 on `activity`. Django uses activities 0040 on `activities_activity` in its own schema. Both use PostgreSQL's built-in GiST range support. No extension, persisted data column, application dual-write, or row backfill is required. PostgreSQL builds entries for existing rows and maintains them on inserts, edits, imports and deletes.

## Before deploying

Check the current table size and count malformed durations. Substitute the appropriate table on Django.

```sql
SELECT pg_size_pretty(pg_total_relation_size('activity'));
SELECT count(*) FILTER (WHERE coalesce(elapsed_seconds,moving_time) < 0) AS negative,
       count(*) FILTER (WHERE coalesce(elapsed_seconds,moving_time) = 0) AS empty
FROM activity;
SELECT to_regclass('idx_activity_recording_span');
```

Investigate an unexpected pre-existing index or malformed recordings. The indexed range is half-open and uses UTC before adding elapsed seconds. Null elapsed time falls back to moving time. Zero duration is empty. Negative duration previously raised an invalid-range error. The new expression treats it as empty and leaves the source record untouched.

## Scheduling

Use a quiet deployment window. A normal transactional CREATE INDEX keeps reads available but holds up writes during construction. The three-second lock timeout bounds lock acquisition only. It does not bound build duration. Pause uploads and let active writes finish before starting the release. Keep the previous version available until the new instance passes its health check.

Flyway runs V117 at startup. A lock timeout rolls back the migration and **prevents the new Spring Boot instance from starting**. Check the startup log for V117 and a lock timeout, identify active writers in pg_stat_activity and let them finish. Restart the new instance to retry Flyway, then verify its health and the index below before resuming uploads. If the release window closes, restore the previous version while V117 remains unapplied. For Django, rerun migrate once the blocker clears. Do not mark a failed migration as successful.

On a local PostgreSQL 16.15 synthetic table with 20,000 existing rows the two migration definitions took 74–77 ms. A concurrent writer waited, then committed an edit and new rows. The updated interval was found through the index. This small-table timing is not a production estimate. Rehearse at representative size before rollout. If that blocking time is unacceptable, plan a separate nontransactional concurrent build and invalid-index recovery before applying these migrations.

## Verification and rollback

```sql
SELECT indisvalid, indisready, pg_size_pretty(pg_relation_size(indexrelid)),
       pg_get_indexdef(indexrelid)
FROM pg_index WHERE indexrelid = 'idx_activity_recording_span'::regclass;
```

Verify both flags, check overlap results before and after the query change and examine historical and pinned plans. Monitor write latency, database load and upload errors. The old query runs with the index present. Revert the query first if necessary. Respect Flyway migration history by retaining V117 in the rollback build. Remove the index only if required, using a new forward Flyway migration with `DROP INDEX idx_activity_recording_span` or migrating Django activities back to 0039 after checking dependencies. Schedule the drop for a quiet window as well.

## Endpoint validation (#726, #727, #728)

The index serves the other side of the join. Keep the anchor CTE materialized so a cached plan cannot drive the lookup from all other activities when the caller pins one ID. In the first inlined prototype both pages touched about 6,042 buffers. Explicit materialization reduced the pinned request to 43 and avoided modifying the service, the API shape or the merge/backfill callers.

Local measurements used the #722 synthetic staging profile at 06015160 with 2,000 primary-athlete activities, a second athlete, one unresolved pair and one resolved pair. The Java images were built separately from main at 6b4c46f3 and the query change on the same base. The profile caps API and PostgreSQL at two CPUs each, with 1,400 and 1,024 MiB respectively. PostgreSQL was 16.14. No live traffic or database was used.

Use the performance runner from #722 against each backend checkout. Run the full scenario sequence before comparing pinned p95. Recreate the disposable database between runs.

```sh
python3 performance/run.py --resources aws-staging --clients 3 --warmup 3 --repeat 20
for clients in 1 3 5 10; do
    python3 performance/run.py --resources aws-staging --reuse-image --clients "$clients" --warmup 3 --repeat 20 --case history --case anchor
done
```

Paired runs with the same seven scenarios, milliseconds. SQL execution is a mean from pg_stat_statements deltas including request overhead. API percentiles use 60 measured requests per endpoint.

| Endpoint | Before p50 | After p50 | Before p95 | After p95 | Before SQL | After SQL |
|---|---:|---:|---:|---:|---:|---:|
| History | 1,406.57 | 14.63 | 1,574.50 | 20.69 | 1,221.92 | 12.04 |
| Pinned | 4.11 | 3.32 | 5.60 | 4.83 | 0.83 | 0.26 |

Separate runs with only the two overlap scenarios show the sensitivity to concurrency and JVM warmup.

| Clients | History p95 ms | Pinned p95 ms | Pinned SQL ms |
|---:|---:|---:|---:|
| 1 | 20.94 | 6.52 | 0.27 |
| 3 | 24.60 | 9.32 | 0.25 |
| 5 | 56.47 | 53.47 | 0.29 |
| 10 | 93.84 | 64.28 | 0.29 |

The proposed 150 ms history and 10 ms pinned p95 targets were met at three clients. Pinned API latency exceeded 10 ms at five and ten clients, despite low mean SQL time. These local runs do not measure production latency. Use the standalone SQL benchmark in #729 to investigate different recording densities and athlete counts.

A separate 60-second mixed run used one persistent worker per endpoint after three warmups each. All 41,110 requests validated. History completed 4,812 requests at 15.38 ms p95, pinned completed 34,231 at 2.61 ms and the 50-activity list completed 2,067 at 46.18 ms. There was no matched mixed control, so these results establish coexistence under this workload only.
