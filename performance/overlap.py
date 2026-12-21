"""Compare overlap plans on a disposable socket-only PostgreSQL cluster (#712)."""

import argparse
import ast
import json
import math
import random
import re
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
SQL = next(
    ast.literal_eval(node.value)
    for node in ast.parse((ROOT / "backend/activities/overlaps.py").read_text()).body
    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_SQL"
)
SPAN = """tsrange(start_date AT TIME ZONE 'UTC',
 (start_date AT TIME ZONE 'UTC') + greatest(coalesce(elapsed_seconds, moving_time), 0) * interval '1 second', '[)')"""
LEGACY = """tstzrange(a.start_date, a.start_date + a.duration_s * interval '1 second')
        && tstzrange(b.start_date, b.start_date + b.duration_s * interval '1 second')"""
JOIN = "a.recording_span && b.recording_span"
PARAMS = dict.fromkeys(re.findall(r"%\((\w+)\)s", SQL))
PARAMS.update(
    athlete_id="u1",
    include_resolved=False,
    cross_sport=False,
    min_overlap_pct=50,
    limit_plus_one=51,
)
PARAMS.update({k: False for k in PARAMS if k.startswith("require_other")})


def check_expressions():
    """Check both backend sources when running after the query rollout."""
    if JOIN not in SQL:
        return
    java = ROOT / "backend_java/src/main"
    sources = [
        (ROOT / "backend/activities/overlaps.py", 2),
        (java / "java/com/cadence/api/activities/ActivityOverlapRepository.java", 2),
        (ROOT / "backend/activities/migrations/0040_activity_recording_span.py", 1),
        (java / "resources/db/migration/V117__activity_recording_span.sql", 1),
    ]
    expected = " ".join(SPAN.lower().split())
    for path, count in sources:
        source = " ".join(path.read_text().lower().split())
        if source.count(expected) != count:
            raise AssertionError(f"Recording range expression changed in {path}")


def queries():
    # Work on both sides of the query rollout. Only substitute the candidate predicate.
    if LEGACY in SQL:
        reference = SQL
        indexed = (
            SQL.replace("anchor_act AS (", "anchor_act AS MATERIALIZED (")
            .replace(LEGACY, JOIN)
            .replace("SELECT id, sport", f"SELECT {SPAN} AS recording_span, id, sport")
        )
    else:
        indexed = SQL
        reference = SQL.replace(
            "anchor_act AS MATERIALIZED (", "anchor_act AS ("
        ).replace(JOIN, LEGACY)
    assert JOIN in indexed and LEGACY in reference
    stored = re.sub(
        r"tsrange\(start_date AT TIME ZONE.*?AS recording_span",
        "span AS recording_span",
        indexed,
        flags=re.S,
    )
    assert stored.count("span AS recording_span") == 2
    return reference, indexed, stored


def seed(db, size, users, density):
    db.execute("DROP TABLE IF EXISTS activities_activity")
    db.execute("""CREATE TABLE activities_activity (
        id varchar(40) PRIMARY KEY, athlete_id varchar(40), sport text, device text, name text,
        start_date timestamptz NOT NULL, elapsed_seconds integer, moving_time integer NOT NULL,
        environment text, avg_power integer, avg_hr integer, avg_cadence integer, avg_core_temp float8,
        primary_activity_id varchar(40))""")
    db.execute(
        """INSERT INTO activities_activity
        SELECT u||'-'||i,'u'||u,case when i%%3=0 then 'bike' else 'run' end,
        case when i%%2=0 then 'A' else 'B' end,'test',
        timestamptz '2020-01-01 23:59:59+00' +
        (i - CASE WHEN i%%100 < %s * 2 AND i%%2=0 AND i>1 THEN 1 ELSE 0 END)*interval '1 day',
        case when i%%4=0 then null else 3600 end,3600,'outdoor',150,120,80,37,null
        FROM generate_series(1,%s) i CROSS JOIN generate_series(1,%s) u""",
        (density, size, users),
    )
    db.execute(
        "CREATE INDEX athlete_date ON activities_activity(athlete_id,start_date)"
    )
    db.execute("ANALYZE activities_activity")


def explain(db, sql, params, runs, target):
    times = []
    for _ in range(runs + 1):
        plan = db.execute(
            "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql, params
        ).fetchone()[0][0]
        times.append(plan["Execution Time"])
    target.write_text(json.dumps(plan, indent=2))
    warm = sorted(times[1:])
    return [
        round(statistics.median(warm), 3),
        warm[math.ceil(0.95 * runs) - 1],
        "span_idx" in str(plan),
    ]


def compare(db, output, runs):
    reference, indexed, stored = queries()
    db.execute("CREATE EXTENSION btree_gist")
    db.execute("SET TIME ZONE 'UTC'")
    print(
        "size users density method median_ms p95_ms indexed anchor_median_ms anchor_p95_ms indexed bytes update_ms insert_ms"
    )
    for size, users, density in [
        (500, 1, 0),
        (1000, 1, 0),
        (2000, 1, 0),
        (5000, 1, 0),
        (10000, 1, 0),
        (2000, 1, 1),
        (2000, 1, 10),
        (2000, 20, 10),
    ]:
        for name, query, definition in [
            ("original", reference, None),
            ("expression", indexed, SPAN),
            ("composite", indexed, "athlete_id, " + SPAN),
            ("stored", stored, "span"),
        ]:
            if name == "original" and size > 2000:
                continue
            seed(db, size, users, density)
            if name == "stored":
                db.execute(
                    f"ALTER TABLE activities_activity ADD span tsrange GENERATED ALWAYS AS ({SPAN}) STORED"
                )
            if definition:
                db.execute(
                    f"CREATE INDEX span_idx ON activities_activity USING gist ({definition})"
                )
            db.execute("ANALYZE activities_activity")
            path = f"{size}-{users}-{density}-{name}"
            results = []
            for label, anchor in [("history", None), ("anchor", "1-1")]:
                results.extend(
                    explain(
                        db,
                        query,
                        dict(PARAMS, activity_id=anchor),
                        runs,
                        output / f"{path}-{label}.json",
                    )
                )
            if name == "expression" and size == 2000 and users == 1 and density == 0:
                if not results[2] or not results[5]:
                    raise AssertionError(
                        f"Missing GiST scan in {path} history or anchor plan"
                    )
            space = (
                db.execute("SELECT pg_relation_size('span_idx')").fetchone()[0]
                if definition
                else 0
            )
            with db.transaction(force_rollback=True):
                write = db.execute("""EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) UPDATE activities_activity
                SET moving_time=moving_time+1 WHERE athlete_id='u1'""").fetchone()[0][
                    0
                ]["Execution Time"]
            insert = db.execute("""EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON)
                INSERT INTO activities_activity (id, athlete_id, moving_time, start_date)
                SELECT 'new-' || i, 'u1', 3600, timestamptz '2025-01-01' + i * interval '1 day'
                FROM generate_series(1,1000) i""").fetchone()[0][0]["Execution Time"]
            print(
                size, users, density, name, *results, space, write, insert, flush=True
            )
            if definition:
                db.execute("DROP INDEX span_idx")


def differential(db):
    reference, indexed, _ = queries()
    seed(db, 300, 3, 10)
    rng = random.Random(712)
    with db.cursor() as cur:
        cur.executemany(
            """UPDATE activities_activity SET
            start_date=timestamptz '2026-03-29 00:00+00' + %s * interval '1 second',
            elapsed_seconds=%s, primary_activity_id=%s WHERE id=%s""",
            [
                (
                    rng.randrange(86400),
                    rng.choice([None, 0, 300, 900, 3600, 90000]),
                    "1-2" if i == 1 else None,
                    f"1-{i}",
                )
                for i in range(1, 301)
            ],
        )
    db.execute(f"CREATE INDEX span_idx ON activities_activity USING gist ({SPAN})")
    db.execute("ANALYZE activities_activity")
    for zone in ("UTC", "Europe/London", "America/New_York"):
        db.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
        for filters in [
            {},
            {"activity_id": "1-10"},
            {"other_device": "A", "device": "B"},
            {"sport": "bike", "cross_sport": True},
            {"include_resolved": True, "min_overlap_pct": 0},
            {"max_start_delta_seconds": 1200, "require_other_power": True},
        ]:
            args = dict(PARAMS, **filters)
            for _ in range(3):
                old = db.execute(reference, args).fetchall()
                result = db.execute(indexed, args)
                new = result.fetchall()
                assert old == new, (zone, filters)
                if len(old) < 51:
                    break
                columns = [col.name for col in result.description]
                last = dict(zip(columns, old[-2], strict=True))
                args.update(
                    cursor_start=last["anchor_start_date"],
                    cursor_anchor_id=last["anchor_id"],
                    cursor_other_id=last["other_id"],
                )
    print("Ordered differential checks passed")


def write_probe(db, runs):
    """Measure the incremental cost of the activity index alongside a 1 Hz record batch."""
    db.execute("""CREATE TABLE write_activity (
        id int PRIMARY KEY, athlete_id text, start_date timestamptz, moving_time integer, elapsed_seconds integer)""")
    db.execute("CREATE INDEX ON write_activity (athlete_id, start_date)")
    db.execute("""CREATE TABLE write_record (
        activity_id int REFERENCES write_activity, ts timestamptz, t int, power int,
        PRIMARY KEY (activity_id,ts))""")
    db.execute("""INSERT INTO write_activity SELECT i,'u',timestamptz '2020-01-01' + i*interval '1 hour',
        3600,NULL FROM generate_series(1,20000) i""")
    for indexed in (False, True):
        if indexed:
            db.execute(f"CREATE INDEX ON write_activity USING gist ({SPAN})")
        times = []
        for n in range(runs + 1):
            with db.transaction(force_rollback=True):
                start = time.perf_counter()
                db.execute(
                    """INSERT INTO write_activity VALUES (0,'u',timestamptz '2025-01-01',3600,NULL)"""
                )
                db.execute("""INSERT INTO write_record SELECT 0,timestamptz '2025-01-01'+i*interval '1 second',
                i, 150+i%100 FROM generate_series(0,3599) i""")
                times.append(1000 * (time.perf_counter() - start))
            db.execute("TRUNCATE write_record")
        print(
            "Activity + 3600 samples, indexed",
            indexed,
            "median ms",
            round(statistics.median(times[1:]), 3),
        )


def main():
    check_expressions()
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("positive run count required")
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="overlap-", dir="/tmp") as directory:
        data = Path(directory) / "data"
        subprocess.run(
            ["initdb", "-D", data, "-A", "trust", "--locale=C", "-E", "UTF8"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        ctl = ["pg_ctl", "-D", data]
        subprocess.run(
            [
                *ctl,
                "-l",
                Path(directory) / "log",
                "-o",
                f"-h '' -k {directory}",
                "start",
            ],
            check=True,
        )
        try:
            with psycopg.connect(
                host=directory,
                dbname="postgres",
                prepare_threshold=None,
                autocommit=True,
            ) as db:
                print(db.info.server_version)
                differential(db)
                write_probe(db, args.runs)
                compare(db, args.output, args.runs)
        finally:
            subprocess.run([*ctl, "stop"], check=True)


if __name__ == "__main__":
    main()
