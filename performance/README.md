# Local Spring Boot benchmark (#718)

This first baseline covers activity pages (#709, #710), workouts (#717), historical and anchored overlap searches (#712) and a six-hour power stream (#711, #716). It uses Python 3.11+ standard library HTTP clients, Docker Compose v2, PostgreSQL 16 and a local JDK 25 for the JMX sampler. Run from this directory.

```sh
python3 run.py > /tmp/cadence-smoke.jsonl
python3 run.py --reuse-image --warmup 3 --repeat 20 > /tmp/cadence-one.jsonl
python3 run.py --reuse-image --warmup 3 --repeat 20 --clients 3 > /tmp/cadence-three.jsonl
python3 run.py --reuse-image --case activities_50 --case activities_200
```

The default builds the local Java checkout. Omit `--reuse-image` after source changes. The build SHA describes HEAD, so record uncommitted backend edits separately. Run only one benchmark at a time. Keep the load generator and Docker resource allocation consistent across comparisons.

## Isolation and cleanup

Every invocation creates a random Compose project. The database is on tmpfs with trust authentication inside its Docker network and no published database port. API and unauthenticated JMX ports bind to host loopback only (18018 and 19018). Use a trusted local Docker engine. Never expose these ports or attach other services to the network. The script has no remote target or external account option. It registers two synthetic athletes and keeps bearer tokens in memory. It does not read the local Cadence database, .env credentials or any exports.

The runner tears down only its own project on completion or error. After a forced kill, use the exact disposable project name printed on stderr, from this directory.

```sh
BENCH_KEY=unused docker compose -f compose.yaml -p REPLACE_WITH_PRINTED_PROJECT down -v
```

## Interpreting results

- The deterministic seed uses fixed dates and arithmetic series, with 2,000 primary athlete activities, a second athlete's sentinel activity, 500 workouts, a duplicate, one unresolved overlap, a threshold event and 32,400 samples spanning multiple partitions. Power and HR vary. GPS is sparse and some HR samples are excluded. Most activities have no streams. This measures specific hot paths, not production database capacity.
- JSON Lines output starts with image, build, PostgreSQL, Python and workload settings. Each following line records a single endpoint. Warmups are sequential and excluded. Each worker sends the configured repeat count sequentially with a persistent connection. The first measured request includes connection setup. Requests per second includes client-side JSON validation. Latency measures through the last response byte before JSON parsing. Percentiles use nearest rank. Three requests are a smoke check only.
- HTTP errors, missing fixture data and connection failures abort the run. Discard partial runs. Check the exit status before comparing reports. There are no hidden retries.
- Database values are differences in pg_stat_statements totals across each workload divided by completed requests. They include authentication, transaction commands and any background activity. They exclude the snapshots themselves. SQL execution time excludes planning, ORM work and round trips. These are estimates, not request traces or deterministic CI gates.
- JMX reports sampled heap and live thread maxima plus process CPU and cumulative GC time deltas over the workload. Sampling occurs at the boundaries and approximately every 100 ms. Short spikes can be missed. Heap is neither container RSS nor allocation rate. The Java container has a 600 MiB memory limit.
- Compare like-for-like runs. Timing is machine dependent. Django, per-request SQL assertions, execution plans, ingestion, alignment, exports and CI regression gates remain separate work under #718.

## Memory diagnostics for #716

Use a Linux cgroup v2 Docker engine. Profile runs include observer overhead. Keep their results separate from latency baselines. The first command can trigger an OOM kill in the disposable API. The second allows more container memory while holding the original heap ceiling constant so Flight Recorder can flush on orderly shutdown.

```sh
python3 run.py --reuse-image --profile --case power_6h --clients 3 --warmup 3 --repeat 20 2>/tmp/stream-memory.log
python3 run.py --reuse-image --profile --case power_6h --clients 3 --warmup 3 --repeat 20 --memory-mb 1024 --heap-mb 360 --jfr 2>/tmp/stream-jfr.log
```

The profile log contains container current, peak and anonymous bytes, JVM heap used/committed/max and non-heap used in bytes, cumulative GC milliseconds, and Native Memory Tracking summaries in MiB. NMT committed memory and container resident charges measure different things. Do not add them together. Use `--arenas 2` to test glibc arena limits. Zero uses allocator defaults.

JFR includes startup and environment metadata. Keep it private and outside Git. After successful shutdown the runner prints its temporary path on stderr. For a single case, use the second JVM timestamp (after warmup) and last timestamp to approximate the measured interval across all threads.

```sh
log=/tmp/stream-jfr.log
recording=$(awk '/^Recording:/{print $2}' "$log")
start=$(grep '^time=' "$log" | sed -n '2p' | cut -c6-18)
end=$(grep '^time=' "$log" | tail -1 | cut -c6-18)
java AllocationSites.java "$recording" "$start" "$end"
```

This reports inclusive stack weights for two specific methods. They can overlap. A sampled allocation is not retained memory. A missing stack or a renamed method can lower attribution.

## Sustained load

Run a single scenario for 60 one-minute load windows with three clients on the disposable stack. The default build uses the current checkout. Add `--reuse-image` only when the image already contains the code under test.

```sh
python3 run.py --case power_6h --clients 3 --warmup 3 --soak-minutes 60 > /tmp/cadence-soak.jsonl
```

After one warmup phase each worker sends requests back to back until the minute ends, finishing the last request. Between windows the runner briefly pauses for database and cgroup v2 snapshots and opens new HTTP connections. This mode supersedes `--repeat`. Allow extra time for setup, snapshots and a two-minute idle recovery phase. Use a single scenario and 1–300 minutes to stay within the synthetic account token lifetime.

Each minute reports nearest-rank p50/p95/p99 latency, throughput, SQL deltas, GC time, thread count, heap low/high samples (roughly one second apart), container usage and the cumulative cgroup peak since startup. Idle samples every 30 seconds report cumulative GC and CPU counters. Compare early and late windows separately. Heap minima are sampled values, not guaranteed post-GC measurements. Check the exit status and all windows before reporting a pass. Request or validation errors abort the run.

With `--profile` in soak mode, stderr includes cgroup samples roughly every five seconds. Each `cgroup` row contains Unix seconds followed by byte counts for current, peak, limit, anonymous, file, kernel, socket, inactive file and slab. Some counters overlap. The sampler runs inside the container. Native Memory Tracking summaries and JVM readings are also recorded about every five seconds and at window boundaries. JVM rows include epoch milliseconds, heap and non-heap bytes, GC milliseconds, direct buffer bytes, available processors and live Java threads.
