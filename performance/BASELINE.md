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
