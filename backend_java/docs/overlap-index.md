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

Use a quiet deployment window. A normal transactional CREATE INDEX keeps reads available but holds up writes during construction. The three-second lock timeout bounds lock acquisition only. It does not bound build duration. If lock acquisition times out, let the transaction roll back, inspect blockers and retry the migration later. Do not mark a failed migration as successful.

On a local PostgreSQL 16.15 synthetic table with 20,000 existing rows the two migration definitions took 74–77 ms. A concurrent writer waited, then committed an edit and new rows. The updated interval was found through the index. This small-table timing is not a production estimate. Rehearse at representative size before rollout. If that blocking time is unacceptable, plan a separate nontransactional concurrent build and invalid-index recovery before applying these migrations.

## Verification and rollback

```sql
SELECT indisvalid, indisready, pg_size_pretty(pg_relation_size(indexrelid)),
       pg_get_indexdef(indexrelid)
FROM pg_index WHERE indexrelid = 'idx_activity_recording_span'::regclass;
```

Verify both flags, check overlap results before and after the query change and examine historical and pinned plans. Monitor write latency, database load and upload errors. The old query runs with the index present. Revert the query first if necessary. Respect Flyway migration history by retaining V117 in the rollback build. Remove the index only if required, using a new forward Flyway migration with `DROP INDEX idx_activity_recording_span` or migrating Django activities back to 0039 after checking dependencies. Schedule the drop for a quiet window as well.
