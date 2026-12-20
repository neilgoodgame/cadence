# Activity overlap benchmark (#712)

Run from the repository root with Python dependencies from backend, and PostgreSQL 16 tools (initdb, pg_ctl, btree_gist) installed locally. Use a new output directory. The script creates a temporary PostgreSQL cluster under /tmp with a private Unix socket and no TCP listener. It never connects to the application database.

```sh
uv run --project backend python performance/overlap.py /tmp/cadence-overlap-plans --runs 20
```

Each case starts with a fresh synthetic table. The script extracts the Django SQL literal without starting Django and changes candidate selection to use the indexed range and materialized anchors. Before the query rollout it supplies the candidate expression itself. Afterward it restores the original join as the control. Plans are JSON from EXPLAIN (ANALYZE, BUFFERS, TIMING OFF), using one warmup and the last measured plan per case. Times exclude planning and response rendering. Runs use custom plans. No prepared statement cache. The temporary cluster alone needs btree_gist to evaluate the composite alternative.

The generated activities start at 23:59:59 UTC on successive days, crossing midnight. Duplicate densities move 1 or 10 starts per hundred onto the prior day's start. The multi-athlete dataset repeats the same timelines 20 times. A separate seeded fixture (712) includes dense and long overlaps, missing and zero durations and mixed sports. Compare every selected column in order for up to three cursor pages across six filter combinations and three session time zones.

## Results on PostgreSQL 16.15

Twenty warm runs, milliseconds. History medians use one athlete unless specified. The slow original join was skipped above 2,000 activities.

| Activities per athlete | Duplicate density | Original | UTC expression | Stored range | Athlete and range | Expression p95 |
|---:|---:|---:|---:|---:|---:|---:|
| 500 | 0% | 34.06 | 2.28 | 2.21 | 2.80 | 2.41 |
| 1,000 | 0% | 134.03 | 4.03 | 3.94 | 5.98 | 4.29 |
| 2,000 | 0% | 530.93 | 8.42 | 8.29 | 13.91 | 8.77 |
| 5,000 | 0% | — | 24.79 | 24.41 | 46.49 | 25.47 |
| 10,000 | 0% | — | 62.91 | 59.20 | 126.30 | 64.43 |
| 2,000 | 1% | 534.90 | 8.15 | 8.00 | 13.69 | 8.47 |
| 2,000 | 10% | 532.33 | 9.42 | 9.19 | 16.17 | 10.32 |
| 2,000 × 20 athletes | 10% | 561.75 | 23.90 | 24.21 | 19.55 | 26.81 |

At 2,000 single-athlete activities the anchored median fell from 0.372 to 0.032 ms. The expression plans used the GiST index at every measured size. The stored range saved about 0.13 ms at 2,000 rows but requires additional table storage and a rewrite. The composite index won on coincident timelines but took 3.56 MiB versus 2.46 MiB for the expression alone and needs an extension. Reconsider it if many athletes record simultaneously and athlete filtering dominates plans.

## Write tradeoff

The expression index occupied 160 KiB at 2,000 rows. In the single synthetic write probe, 1,000 inserts rose from 1.26 to 2.83 ms and updating 2,000 moving times rose from 4.51 to 6.25 ms. A separate logged-table check (20 sequential batches of 1,000 inserts) measured median 1.30 to 4.95 ms on the Java table shape and 1.26 to 5.23 ms on Django's. These are narrow synthetic tables without full ingestion costs. The proposed 10% relative write budget was exceeded. The absolute extra cost is about 4 microseconds per inserted row in the logged test. Verify representative upload throughput before deployment.


For an activity plus 3,600 synthetic 1 Hz samples, the median of 20 batches went from 7.052 to 7.351 ms (+4.2%). The probe includes the activity foreign key and sample primary key, rolls back each batch and excludes commit, parsing and post-processing. It shows why the isolated row-write penalty should be weighed against total import time.

## Planner caveat

An initial prototype with inlined anchor and other CTEs was fast in the custom plans but regressed under repeated Java requests. After a history workload, a pinned request touched about 6,042 buffers, similar to a complete history scan. Materializing only the filtered anchors keeps the GiST index available on the other side. Always benchmark history followed by pinned requests on the same warm connections as well as checking the standalone plans.
