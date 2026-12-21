"""Disposable Java/API performance smoke and repeat benchmarks for #718."""

import argparse
import base64
import http.client
import json
import math
import os
import secrets
import sys
import tempfile
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CASES = {
    "activities_1": ("activities?limit=1", 1),
    "activities_50": ("activities?limit=50", 50),
    "activities_200": ("activities?limit=200", 200),
    "workouts": ("workouts", 500),
    "history": ("activities/overlaps", 1),
    "anchor": ("activities/overlaps?activityId=bench-1", 1),
    "power_6h": ("activities/bench-1/streams?fields=power", 21600),
}
SNAPSHOT = """
SELECT json_build_object('calls',sum(calls),'sql_ms',sum(total_exec_time),
    'hits',sum(shared_blks_hit),'reads',sum(shared_blks_read),'temp_blocks',sum(temp_blks_written))
FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname='bench')
AND query NOT LIKE '%pg_stat_statements%';
"""


def sql(compose, statement):
    return subprocess.check_output(
        [
            *compose,
            "exec",
            "-T",
            "db",
            "psql",
            "-XqAt",
            "-U",
            "postgres",
            "-d",
            "bench",
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input=statement,
        text=True,
        timeout=60,
    )


def register(name):
    conn = http.client.HTTPConnection("127.0.0.1", 18018, timeout=15)
    try:
        data = dict(
            email=f"{name}@example.invalid",
            name="Test Athlete",
            password=secrets.token_hex(16) + "Z9!",
        )
        conn.request(
            "POST",
            "/v1/auth/register",
            json.dumps(data),
            {"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        if response.status not in (200, 201):
            raise RuntimeError(f"registration HTTP {response.status}")
        return json.load(response)["tokens"]["access_token"]
    finally:
        conn.close()


def worker(token, path, expected, count, deadline=None):
    conn = http.client.HTTPConnection("127.0.0.1", 18018, timeout=30)
    samples = []
    try:
        while len(samples) < count if deadline is None else time.monotonic() < deadline:
            start = time.perf_counter()
            conn.request(
                "GET", "/v1/" + path, headers={"Authorization": "Bearer " + token}
            )
            response = conn.getresponse()
            body = response.read()
            elapsed = (time.perf_counter() - start) * 1000
            if response.status != 200:
                raise RuntimeError(f"{path}: HTTP {response.status}")
            result = json.loads(body)
            rows = result["fields"]["power"] if "/streams" in path else result["data"]
            if len(rows) != expected or any(
                row.get("id") == "other" for row in rows if isinstance(row, dict)
            ):
                raise RuntimeError(
                    f"{path}: unexpected fixture result ({len(rows)} rows)"
                )
            samples.append(elapsed)
        return samples, time.perf_counter()
    finally:
        conn.close()


def sample(monitor, profile=False):
    monitor.stdin.write("profile\n" if profile else "sample\n")
    monitor.stdin.flush()
    line = monitor.stdout.readline()
    if not line:
        raise RuntimeError("Lost JMX connection to benchmark JVM")
    return json.loads(line)


def container_memory(compose):
    current, peak = subprocess.check_output(
        [
            *compose,
            "exec",
            "-T",
            "api",
            "cat",
            "/sys/fs/cgroup/memory.current",
            "/sys/fs/cgroup/memory.peak",
        ],
        timeout=10,
        text=True,
    ).split()
    return {"container_bytes": int(current), "container_peak_bytes": int(peak)}


AWS_LIMITS = {"aws-staging": 1400, "aws-legacy": 600, "aws-optimised": 1024}


def resources(compose, service):
    data = subprocess.check_output(
        [
            *compose,
            "exec",
            "-T",
            service,
            "cat",
            "/sys/fs/cgroup/cpu.max",
            "/sys/fs/cgroup/memory.max",
            "/sys/fs/cgroup/memory.swap.max",
            "/sys/fs/cgroup/cpu.stat",
        ],
        text=True,
        timeout=10,
    ).splitlines()
    quota, period = data[0].split()
    counters = dict(line.split() for line in data[3:])
    return {
        "cpus": None if quota == "max" else int(quota) / int(period),
        "memory_bytes": int(data[1]),
        "swap_bytes": int(data[2]),
        **{
            key: int(counters[key])
            for key in ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")
        },
    }


def verify_limits(compose, args, jvm):
    limits = {}
    for service, mb in (("api", args.memory_mb), ("db", 1024)):
        r = resources(compose, service)
        if r["cpus"] != 2 or r["memory_bytes"] != mb * 1024**2 or r["swap_bytes"] != 0:
            raise RuntimeError(f"Unexpected {service} cgroup limits: {r}")
        limits[service] = r
    if jvm["cpus"] != 2:
        raise RuntimeError("Expected two JVM-visible processors")
    print(json.dumps({"limits": limits, "jvm": jvm}), flush=True)


def measure(compose, monitor, token, case, args, duration=None):
    path, expected = CASES[case]
    if duration is None:
        worker(token, path, expected, args.warmup)
    initial = (
        {s: resources(compose, s) for s in ("api", "db")}
        if args.resources in AWS_LIMITS
        else {}
    )
    before = json.loads(sql(compose, SNAPSHOT))
    jvm = [sample(monitor, args.profile)]
    with ThreadPoolExecutor(args.clients) as pool:
        start = time.perf_counter()
        deadline = time.monotonic() + duration if duration else None
        jobs = [
            pool.submit(worker, token, path, expected, args.repeat, deadline)
            for _ in range(args.clients)
        ]
        while wait(jobs, timeout=1 if duration else 0.1).not_done:
            jvm.append(
                sample(monitor, args.profile and len(jvm) % (5 if duration else 4) == 0)
            )
        jvm.append(
            sample(monitor, args.profile and len(jvm) % (5 if duration else 4) == 0)
        )
        results = [job.result() for job in jobs]
        times = sorted(t for samples, _ in results for t in samples)
        elapsed = max(end for _, end in results) - start
    after = json.loads(sql(compose, SNAPSHOT))
    cpu = {}
    for service, old in initial.items():
        new = resources(compose, service)
        cpu[service] = {
            key: new[key] - old[key]
            for key in ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")
        }
    n = len(times)
    return {
        "case": case,
        "cgroup_cpu": cpu,
        "elapsed_s": round(elapsed, 3),
        "heap_low_bytes": min(s["heap_bytes"] for s in jvm),
        "p99_ms": round(times[math.ceil(n * 0.99) - 1], 2),
        "rps": round(n / elapsed, 2),
        "requests": n,
        "p50_ms": round(times[math.ceil(n * 0.5) - 1], 2),
        "p95_ms": round(times[math.ceil(n * 0.95) - 1], 2),
        "db_per_request": {
            key: round((after[key] - before[key]) / n, 2) for key in before
        },
        "sampled_peak_heap_bytes": max(s["heap_bytes"] for s in jvm),
        "peak_threads": max(s["threads"] for s in jvm),
        "gc_ms": jvm[-1]["gc_ms"] - jvm[0]["gc_ms"],
        "process_cpu_ms": (jvm[-1]["cpu_ns"] - jvm[0]["cpu_ns"]) / 1e6,
    }


def soak(compose, monitor, token, case, args):
    worker(token, *CASES[case], args.warmup)
    for minute in range(1, args.soak_minutes + 1):
        result = measure(compose, monitor, token, case, args, duration=60)
        print(
            json.dumps({"minute": minute, **result, **container_memory(compose)}),
            flush=True,
        )
    for second in range(0, 121, 5):
        if second:
            time.sleep(5)
        if second % 30:
            if args.profile:
                sample(monitor, True)
            continue
        print(
            json.dumps(
                {
                    "idle_s": second,
                    **sample(monitor, args.profile),
                    **container_memory(compose),
                }
            ),
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--clients", type=int, default=1, choices=range(1, 11))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--reuse-image", action="store_true")
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--heap-mb", type=int)
    parser.add_argument("--jfr", action="store_true")
    parser.add_argument("--memory-mb", type=int)
    parser.add_argument("--resources", choices=["local", *AWS_LIMITS], default="local")
    parser.add_argument("--arenas", type=int, default=0)
    parser.add_argument("--soak-minutes", type=int, default=0)
    args = parser.parse_args()
    aws = args.resources in AWS_LIMITS
    if aws and args.memory_mb is not None:
        parser.error("--memory-mb is only available with --resources local")
    if args.memory_mb is None:
        args.memory_mb = AWS_LIMITS.get(args.resources, 600)
    if args.soak_minutes and (
        not 1 <= args.soak_minutes <= 300 or len(args.case or []) != 1
    ):
        parser.error("soak requires one --case and 1 to 300 minutes")
    if (
        args.memory_mb < 256
        or args.arenas < 0
        or (args.heap_mb is not None and args.heap_mb <= 0)
    ):
        parser.error("invalid memory or arena limit")
    os.environ["BENCH_MEMORY_MB"] = str(args.memory_mb)
    os.environ["BENCH_ARENAS"] = str(args.arenas)
    os.environ["BENCH_JAVA_OPTIONS"] = f"-Xmx{args.heap_mb}m" if args.heap_mb else ""
    if aws:
        os.environ["BENCH_JAVA_OPTIONS"] += " -XX:ActiveProcessorCount=2"
    if args.jfr:
        os.environ["BENCH_JAVA_OPTIONS"] += (
            " -XX:StartFlightRecording=settings=profile,disk=true,maxsize=64m,filename=/tmp/api.jfr,dumponexit=true"
        )
    if min(args.warmup, args.repeat) < 1:
        parser.error("repeat and warmup must be positive")
    os.chdir(ROOT)
    os.environ["BENCH_KEY"] = base64.b64encode(os.urandom(32)).decode()
    compose = [
        "docker",
        "compose",
        "-f",
        "compose.yaml",
        "-f",
        "compose.aws.yaml" if aws else "compose.local.yaml",
        "-p",
        "bench718" + secrets.token_hex(5),
    ]
    print("Disposable project:", compose[-1], file=sys.stderr)
    if not args.reuse_image:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(
            [*compose, "build", "--build-arg", "GIT_SHA=" + sha, "api"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    stats = None
    try:
        subprocess.run([*compose, "up", "-d", "--no-build"], check=True)
        for _ in range(120):
            conn = http.client.HTTPConnection("127.0.0.1", 18018, timeout=2)
            try:
                conn.request("GET", "/healthz")
                response = conn.getresponse()
                if response.status == 200:
                    build = json.load(response)["build"]
                    break
            except OSError:
                pass
            finally:
                conn.close()
            time.sleep(1)
        else:
            raise RuntimeError("API not ready")
        token = register("a")
        register("b")
        sql(compose, (ROOT / "seed.sql").read_text())
        image = subprocess.check_output(
            [*compose, "images", "-q", "api"], text=True
        ).strip()
        print(
            json.dumps(
                dict(
                    python=sys.version.split()[0],
                    build=build,
                    image=image,
                    postgres=sql(compose, "SHOW server_version;").strip(),
                    settings=vars(args),
                )
            ),
            flush=True,
        )
        if args.profile:
            # Keep one shell open for the entire run. memory.stat distinguishes
            # anonymous pages from reclaimable filesystem cache.
            sampler = """
                cd /sys/fs/cgroup || exit 1
                while true; do
                    read current < memory.current
                    read peak < memory.peak
                    read limit < memory.max
                    awk -v now="$(date +%s)" -v mem="$current" -v peak="$peak" -v limit="$limit" '
                        /^(anon|file|kernel|sock|inactive_file|slab) / {v[$1]=$2}
                        END {print "cgroup",now,mem,peak,limit,v["anon"],v["file"],v["kernel"],v["sock"],v["inactive_file"],v["slab"]}
                    ' memory.stat
                    sleep "$1"
                done
            """
            stats = subprocess.Popen(
                [
                    *compose,
                    "exec",
                    "-T",
                    "api",
                    "sh",
                    "-c",
                    sampler,
                    "sampler",
                    "5" if args.soak_minutes else "0.1",
                ],
                stdout=sys.stderr,
            )
        with subprocess.Popen(
            [*compose, "run", "--rm", "--no-deps", "-T", "monitor"]
            + (["soak" if args.soak_minutes else "profile"] if args.profile else []),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as monitor:
            jvm = sample(monitor)
            if aws:
                verify_limits(compose, args, jvm)
            for case in args.case or CASES:
                print("Measuring", case, file=sys.stderr)
                if args.soak_minutes:
                    soak(compose, monitor, token, case, args)
                    continue
                print(
                    json.dumps(measure(compose, monitor, token, case, args)), flush=True
                )
            sample(monitor, args.profile)
        if args.jfr:
            subprocess.run([*compose, "stop", "api"], check=True)
            folder = Path(tempfile.mkdtemp(prefix="cadence-jfr-"))
            subprocess.run(
                [*compose, "cp", "api:/tmp/api.jfr", str(folder / "api.jfr")],
                check=True,
                stdout=sys.stderr,
            )
            print("Recording:", folder / "api.jfr", file=sys.stderr)
    except Exception:
        container = subprocess.check_output(
            [*compose, "ps", "-aq", "api"], text=True
        ).strip()
        if container:
            subprocess.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "API exit={{.State.ExitCode}} OOMKilled={{.State.OOMKilled}}",
                    container,
                ],
                stdout=sys.stderr,
            )
        subprocess.run(
            [*compose, "ps", "-a", "--format", "{{.Service}} {{.Status}}"],
            stdout=sys.stderr,
        )
        raise
    finally:
        subprocess.run([*compose, "down", "-v"], check=True)
        if stats is not None:
            stats.wait(timeout=10)


if __name__ == "__main__":
    main()
