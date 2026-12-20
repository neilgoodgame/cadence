# First Java measurements for #718

Spring Boot at `0a8be246`, 600 MiB container, local Docker, JDK 25 and PostgreSQL 16.16. Each run used fresh synthetic fixtures, three warmups per case and 20 requests per worker. The table includes only the completed one-worker run. These observations are not CI thresholds. See [the runner notes](README.md) for scope and methodology.

| Clients | Case | Requests/s | p50 ms | p95 ms | SQL calls/req | SQL ms/req | Sampled heap MiB | GC ms |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | activities_1 | 112.31 | 8.23 | 11.23 | 12.0 | 0.24 | 104.4 | 0 |
| 1 | activities_50 | 26.48 | 36.72 | 43.34 | 258.0 | 0.84 | 132.5 | 5 |
| 1 | activities_200 | 10.27 | 91.25 | 107.06 | 1008.0 | 2.37 | 138.9 | 13 |
| 1 | workouts | 20.46 | 46.46 | 56.8 | 505.0 | 0.99 | 139.8 | 8 |
| 1 | history | 1.2 | 940.96 | 951.88 | 5.0 | 824.86 | 113.5 | 0 |
| 1 | anchor | 265.98 | 3.47 | 4.39 | 5.0 | 0.71 | 122.5 | 0 |
| 1 | power_6h | 22.99 | 39.85 | 48.61 | 9.0 | 7.53 | 191.6 | 46 |

## Concurrent stream failure (#716)

The full three-client run exited 137 during the last case. Repeating the stream case alone with the same synthetic athlete on a fresh stack also failed. Docker inspect reported **OOMKilled=true**, exit 137 for the API container. The JMX disconnect is a consequence of losing the process. The benchmark does not establish which memory category caused the kill. No timings from incomplete runs are included.

```sh
python3 run.py --reuse-image --case power_6h --clients 3 --warmup 3 --repeat 20
```

Only run this against the disposable project. A 600 MiB container limit covers heap, native memory, threads and other charges. Check cgroup memory and JVM native memory alongside heap before assigning a cause. An earlier short smoke run also disconnected during activity list warmup without an OOM flag captured. Its retry completed.

### Memory investigation

At 600 MiB with default heap settings the last JMX reading before another confirmed kill showed 137 MiB used and 152 MiB committed heap, with 165 MiB used non-heap. Container memory was already 561 MiB at the first cgroup reading, before measured requests. Last sampled usage was 582 MiB. Samples can miss the final spike. A 220 MiB heap cap alone also failed before measurements began.

With two glibc arenas and the default heap, one of three runs completed 60 requests. With two arenas and a 220 MiB heap, two of three longer runs completed 300 requests each. All three failures in these two groups were confirmed OOM kills. Neither configuration reliably resolves the problem.

A separate 1 GiB diagnostic run with a 360 MiB heap and JFR completed 60 requests. The cgroup peak was 693 MiB. NMT at the end showed 260 MiB committed heap, 108 MiB metaspace, 67 MiB GC, 52 MiB code and 38 MiB tracing among other categories. Recording adds overhead.

Across 360 JFR allocation samples during the measured window, 87.1% of sampled weight included StreamService.getStreams and 56.4% included Spring Data ProxyProjectionFactory.createProjection. Follow up in #716 by testing a narrow power projection without per-row proxies. Compare output, allocation weights and repeated 600 MiB runs. The samples identify allocation pressure, not a proven leak or the precise trigger of the kill.

## Selective JDBC reads (#716)

The Java service now selects only the requested columns and appends JDBC values to the response arrays. Rebuilt from the working tree based on 83f3858a (image label 83f3858a-selective-jdbc). Same seeded six-hour power stream, three clients, three sequential warmups, default allocator and heap settings.

| 600 MiB run | Requests | Requests/s | p50 ms | p95 ms | SQL ms/request |
|---|---:|---:|---:|---:|---:|
| 1 | 60 | 76.06 | 32.73 | 50.77 | 4.60 |
| 2 | 60 | 106.57 | 25.02 | 33.48 | 3.52 |
| 3 | 60 | 97.30 | 25.07 | 40.75 | 3.55 |
| 4 | 300 | 140.60 | 18.30 | 25.19 | 3.27 |
| 5 | 300 | 133.13 | 19.50 | 27.86 | 3.33 |
| 6 | 300 | 140.28 | 17.82 | 26.51 | 3.26 |

All six runs completed. The previous 600 MiB reproduction failed, so there is no completed pre-change timing at this limit. These are short local tests, not a soak test.

| Diagnostic run (1 GiB, 360 MiB heap, JFR, 60 requests) | Previous | Selective JDBC |
|---|---:|---:|
| Requests/s | 53.47 | 91.62 |
| p95 ms | 73.81 | 43.62 |
| SQL execution ms/request | 7.84 | 3.76 |
| Sampled peak heap MiB | 203 | 146 |
| Cgroup peak MiB | 693 | 602 |
| GC ms | 81 | 15 |
| Projection factory weight | 56.4% | 0.0% |

One recording per version. The new recording contained 240 allocation samples. The service still buffers the selected arrays and accounted for 88.4% of sampled weight in this isolated workload. Cycling also skips the running power ceiling lookup. The observed gain reflects both changes. Use the README diagnostic commands and repeat with 100 requests per worker for the longer runs.

## Sustained three-client stream failure (#716)

**Failed in minute five.** The selective JDBC image (83f3858a-selective-jdbc, image 6f9841b64afe) passed the short runs above but did not sustain the same workload. The intended run was 60 one-minute windows at 600 MiB with default JVM and allocator settings, three sequential warmups and three workers fetching the six-hour power stream. See the sustained load command in README.md.

Docker inspect confirmed API exit 137 and OOMKilled=true. PostgreSQL was healthy. The last four completed windows contained 43,253 successful requests. The partial fifth window and idle recovery measurements are unavailable.

| Minute | Requests | p95 ms | p99 ms | Heap low MiB | Heap high MiB | Container end MiB | GC ms |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 10399 | 21.69 | 25.23 | 78.24 | 141.75 | 598.49 | 1298 |
| 2 | 10741 | 20.84 | 24.15 | 79.48 | 141.51 | 599.73 | 1337 |
| 3 | 11064 | 20.45 | 23.71 | 80.28 | 141.01 | 599.70 | 1359 |
| 4 | 11049 | 20.4 | 23.52 | 79.82 | 140.50 | 600.00 | 1383 |

The cgroup peak reached 600 MiB. The heap samples did not show comparable growth. This does not establish a native leak. Container charges can include file cache, allocator overhead and diagnostic processes. The brief cgroup reads run inside the container between windows. A follow-up should measure anonymous and file-backed usage externally and compare native memory categories over time.

## One-hour capacity test (#716, #718)

Passed on 20 December 2026 using the same selective JDBC image (6f9841b64afe), PostgreSQL 16.16, three clients, 18 JVM-visible processors, default allocator, no JFR. The maximum heap was 360 MiB in both this and the failed 600 MiB test. The larger container was profiled throughout.

```sh
python3 run.py --case power_6h --clients 3 --warmup 3 --soak-minutes 60 --memory-mb 1024 --heap-mb 360 --profile > /tmp/soak.jsonl 2>/tmp/soak.log
```

There were 584,010 validated responses over 3,600.745 seconds of active requests (162.19 requests/s). Median minute p50/p95/p99 was 16.00/22.06/25.30 ms. The highest minute p95 was 27.12 ms. PostgreSQL averaged 8 calls and 3.55 ms of execution per request. GC accumulated 49.95 seconds across load windows.

| Minutes | Requests | Requests/s | Median minute p95 (ms) | Container at window end (MiB) |
|---|---:|---:|---:|---:|
| 1–10 | 92,264 | 153.74 | 23.67 | 789.9 |
| 11–20 | 101,831 | 169.68 | 20.92 | 790.2 |
| 21–30 | 102,149 | 170.21 | 20.68 | 789.3 |
| 31–40 | 96,603 | 160.97 | 22.48 | 727.8 |
| 41–50 | 93,530 | 155.85 | 24.59 | 708.7 |
| 51–60 | 97,633 | 162.69 | 23.08 | 711.4 |

The peak of 794.4 MiB was reached by minute 20. File-backed memory fell from about 115 to 29 MiB. Anonymous memory grew from about 667 MiB at minute 20 to 672 MiB near the end. Sampled heap peaked at 143.75 MiB, with 155 MiB committed after warmup. Direct buffers held at 10 KiB. Metaspace committed settled at 110 MiB and GC native memory at 64 MiB. After 120 seconds idle the heap fell from 132 to 71 MiB, live threads fell to 23 and the container still used 710 MiB.

This supports a capacity constraint at 600 MiB for this local workload. It does not exclude slow native growth. A 768 MiB limit would be below the observed peak but could reclaim some cache. Compare the actual deployment CPU allocation and representative mixed traffic before changing infrastructure.

## Local staging profile, 20 December 2026

A read-only AWS check confirmed the staging t4g.small host, 1400 MiB API limit with swap disabled, no separate CPU quota and a db.t4g.micro PostgreSQL 16.14 database with gp3 storage. The EC2 credit mode was unlimited. All test traffic below was local. See README for the staging commands and emulation limits.

The runner verified two CPU equivalents per service, 1400 MiB API memory, 1024 MiB database memory and zero swap. The JVM saw two processors and an 840 MiB heap ceiling. The API image matched the previous selective JDBC run. The local database used a disposable disk volume.

Three clients and 20 repetitions each completed all seven smoke cases. P95 was 71 ms for one activity, 125 ms for 50, 157 ms for 200, 182 ms for workouts, 1680 ms for historical overlaps, 5 ms for anchored overlaps and 46 ms for power. PostgreSQL was throttled in 254 quota periods during the history case.

| Three-client power stream, 60 minutes | Prior local test | Local staging profile |
|---|---:|---:|
| Successful requests | 584,010 | 663,127 |
| Requests/s | 162.19 | 184.16 |
| Median minute p95 ms | 22.06 | 18.33 |
| Peak API container MiB | 794.4 | 544.2 |
| Sampled peak heap MiB | 143.75 | 193 |
| Peak sampled JVM threads | 43 | 27 |
| GC seconds | 49.95 | 36.41 |

The worst staging-profile minute p95 was 23.43 ms. CPU throttling occurred in 569 of 36,224 API quota periods and 8 of 36,184 database periods during the soak. After two idle minutes heap fell from 191 to 72 MiB while the API container stayed near 543 MiB. CPU visibility, heap sizing, PostgreSQL version and storage all changed. These results cannot isolate a single cause or establish a safe lower production limit.
