# Activity overlap benchmark (#712)

Run from the repository root with Python dependencies from backend, and PostgreSQL 16 tools (initdb, pg_ctl, btree_gist) installed locally. Use a new output directory. The script creates a temporary PostgreSQL cluster under /tmp with a private Unix socket and no TCP listener. It never connects to the application database.

```sh
uv run --project backend python performance/overlap.py /tmp/cadence-overlap-plans --runs 20
```

Each case starts with a fresh logged table in the disposable cluster. Autocommit makes seed data, indexes and statistics visible before measurements. Each update probe and each activity-plus-samples batch runs in its own rolled-back transaction. The script extracts the Django SQL literal without starting Django and changes candidate selection to use the indexed range and materialized anchors. Before the query rollout it supplies the candidate expression itself. Afterward it restores the original join as the control. Plans are JSON from EXPLAIN (ANALYZE, BUFFERS, TIMING OFF), using one warmup and the last measured plan per case. Times exclude planning and response rendering. Runs use custom plans. No prepared statement cache. The temporary cluster alone needs btree_gist to evaluate the composite alternative.

The benchmark requires GiST scans in both 2,000-row single-athlete plans at zero density. After the query rollout it also compares both backend range expressions and migrations to the benchmark expression.

The generated activities start at 23:59:59 UTC on successive days, crossing midnight. Duplicate densities move 1 or 10 starts per hundred onto the prior day's start. The multi-athlete dataset repeats the same timelines 20 times. A separate seeded fixture (712) includes dense and long overlaps, missing and zero durations and mixed sports. Compare every selected column in order for up to three cursor pages across six filter combinations and three session time zones.

## Results on PostgreSQL 16.15

Twenty warm runs, milliseconds. History medians use one athlete unless specified. The slow original join was skipped above 2,000 activities.

| Activities per athlete | Duplicate density | Original | UTC expression | Stored range | Athlete and range | Expression p95 |
|---:|---:|---:|---:|---:|---:|---:|
| 500 | 0% | 32.42 | 2.16 | 2.06 | 2.65 | 2.33 |
| 1,000 | 0% | 130.40 | 3.89 | 3.96 | 5.83 | 4.19 |
| 2,000 | 0% | 521.65 | 7.96 | 7.75 | 13.35 | 8.18 |
| 5,000 | 0% | — | 23.32 | 22.50 | 43.73 | 23.65 |
| 10,000 | 0% | — | 60.12 | 58.44 | 122.56 | 61.18 |
| 2,000 | 1% | 533.36 | 8.09 | 7.99 | 13.59 | 8.28 |
| 2,000 | 10% | 535.76 | 8.81 | 8.97 | 14.42 | 9.08 |
| 2,000 × 20 athletes | 10% | 567.77 | 26.05 | 26.13 | 19.86 | 26.90 |

At 2,000 single-athlete activities the anchored median fell from 0.335 to 0.022 ms. The expression plans used the GiST index at every measured size. The stored range performed similarly at 2,000 rows and requires additional table storage and a rewrite. The composite index won on coincident timelines but took 3.56 MiB versus 2.46 MiB for the expression alone and needs an extension. Reconsider it if many athletes record simultaneously and athlete filtering dominates plans.

## Write tradeoff

The expression index occupied 160 KiB at 2,000 rows. On a logged table with 2,000 existing rows, a single 1,000-row insert rose from 1.26 to 2.86 ms and updating 2,000 moving times rose from 4.51 to 6.50 ms. These EXPLAIN execution times exclude commit. The narrow insert exceeded the proposed 10% relative write budget. Verify representative upload throughput before deployment.

For an activity plus 3,600 synthetic 1 Hz samples, the median of 20 batches went from 6.504 to 6.707 ms (+3.1%). The probe includes the activity foreign key and sample primary key and excludes commit, parsing and post-processing. These synthetic measurements do not establish end-to-end import overhead.

## Planner caveat

An initial prototype with inlined anchor and other CTEs was fast in the custom plans but regressed under repeated Java requests. After a history workload, a pinned request touched about 6,042 buffers, similar to a complete history scan. Materializing only the filtered anchors keeps the GiST index available on the other side. Always benchmark history followed by pinned requests on the same warm connections as well as checking the standalone plans.
