"""Issue #636 (part 1): regenerates the shared stream-flag detector fixtures in this directory.

Each fixture is {description, detector, field, params, threshold_power, series: {hr, cadence,
power}, expected}. Series are arrays indexed by second (null = no sample). `expected` is written
by hand here from how each series was built - never computed by running a detector - and lists
[start_t, end_t] pairs (plus multiplier for cadence_lock).

The real_*.json files are not generated here: they are excerpts (per-second HR, cadence and power
only) of two recorded runs, used with the athlete's permission. Their `expected` values are the
detector output at the time, checked against the lock visible in the data.

The JSON files are the parity guard between backends: pytest reads them from here and
backend_java's detector tests read byte-identical copies from
backend_java/src/test/resources/stream-flag-fixtures/. After regenerating, copy them across:

    uv run python activities/tests/fixtures/stream_flags/generate.py
    cp activities/tests/fixtures/stream_flags/*.json ../backend_java/src/test/resources/stream-flag-fixtures/
"""

import json
import math
import random
from pathlib import Path

HERE = Path(__file__).parent


def _noise(rng: random.Random, n: int, amplitude: int) -> list[int]:
    return [rng.randint(-amplitude, amplitude) for _ in range(n)]


def _write(name: str, fixture: dict) -> None:
    (HERE / f"{name}.json").write_text(json.dumps(fixture, separators=(",", ":")) + "\n")


def _smooth(power: list[int], tau_s: int) -> list[float]:
    alpha = 1.0 - math.exp(-1.0 / tau_s)
    out, value = [], 0.0
    for p in power:
        value += alpha * (p - value)
        out.append(value)
    return out


def _interval_power(rng: random.Random, n: int) -> list[int]:
    """Alternating 300 s blocks at 160 W and 260 W with +/-10 W noise - enough power variation for
    the model's b to be identifiable."""
    return [(160 if (t // 300) % 2 == 0 else 260) + rng.randint(-10, 10) for t in range(n)]


def _model_hr(rng: random.Random, power: list[int]) -> list[int]:
    """HR = 60 + 0.4 x P~(45 s) + 0.5 bpm/min drift, +/-2 bpm noise."""
    smoothed = _smooth(power, 45)
    return [round(60 + 0.4 * smoothed[t] + 0.5 * t / 60.0) + rng.randint(-2, 2) for t in range(len(power))]


def cadence_lock_fixtures() -> None:
    rng = random.Random(636_1)
    # Steady x2 lock: HR ramps from rest over 30 s, sits on 2 x cadence (+/-2) for 600 s, then
    # drops to the true pulse (~115) with cadence unchanged.
    cadence = [79 + rng.randint(-1, 1) for _ in range(900)]
    hr = [60 + 3 * t for t in range(30)]
    hr += [2 * cadence[t] + rng.randint(-2, 2) for t in range(30, 630)]
    hr += [115 + rng.randint(-3, 3) for _ in range(630, 900)]
    _write(
        "cadence_lock_steady_x2",
        {
            "description": "600 s steady lock at HR = 2 x cadence, then a drop to the true pulse",
            "detector": "cadence_lock",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "cadence": cadence},
            "expected": [{"start_t": 30, "end_t": 629, "multiplier": 2}],
        },
    )

    # x1: a device that already reports steps/min.
    rng = random.Random(636_2)
    cadence = [158 + rng.randint(-1, 1) for _ in range(600)]
    hr = [110 + rng.randint(-3, 3) for _ in range(120)]
    hr += [cadence[t] + rng.randint(-2, 2) for t in range(120, 480)]
    hr += [112 + rng.randint(-3, 3) for _ in range(480, 600)]
    _write(
        "cadence_lock_steady_x1",
        {
            "description": "360 s lock at HR = cadence (steps/min device)",
            "detector": "cadence_lock",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "cadence": cadence},
            "expected": [{"start_t": 120, "end_t": 479, "multiplier": 1}],
        },
    )

    # 59 s lock - one second short of the default minimum.
    rng = random.Random(636_3)
    cadence = [80] * 300
    hr = [120 + rng.choice([-4, 4, 5, -5]) for _ in range(100)]
    hr += [160] * 59
    hr += [120 + rng.choice([-4, 4, 5, -5]) for _ in range(159, 300)]
    _write(
        "cadence_lock_59s",
        {
            "description": "a 59 s lock is not flagged at the default 60 s minimum",
            "detector": "cadence_lock",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "cadence": cadence},
            "expected": [],
        },
    )

    # A single 178 glitch in the middle of a lock doesn't split it.
    rng = random.Random(636_4)
    cadence = [80] * 700
    hr = [118 + rng.choice([-5, 5]) for _ in range(50)]
    hr += [160 + rng.randint(-2, 2) for _ in range(50, 650)]
    hr[400] = 178
    hr += [118 + rng.choice([-5, 5]) for _ in range(650, 700)]
    _write(
        "cadence_lock_with_glitch",
        {
            "description": "a one-second 178 bpm glitch inside a 600 s lock does not split it",
            "detector": "cadence_lock",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "cadence": cadence},
            "expected": [{"start_t": 50, "end_t": 649, "multiplier": 2}],
        },
    )


def hr_model_fixtures() -> None:
    rng = random.Random(636_5)
    power = _interval_power(rng, 2400)
    hr = _model_hr(rng, power)
    _write(
        "hr_model_clean",
        {
            "description": "HR follows the power model throughout - nothing flagged",
            "detector": "hr_model",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "power": power},
            "expected": [],
        },
    )
    blocked = list(hr)
    for t in range(1200, 1320):
        blocked[t] += 40
    _write(
        "hr_model_block",
        {
            "description": "a +40 bpm 120 s block injected into model-following HR",
            "detector": "hr_model",
            "field": "heartrate",
            "params": {},
            "series": {"hr": blocked, "power": power},
            "expected": [{"start_t": 1200, "end_t": 1319}],
        },
    )


def spike_fixtures() -> None:
    rng = random.Random(636_6)
    hr = [155 + rng.randint(-1, 1) for _ in range(300)]
    hr[150] = 178
    _write(
        "spike_hr_single",
        {
            "description": "one 178 bpm second in a steady 155 bpm stream",
            "detector": "spike",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr},
            "expected": [{"start_t": 150, "end_t": 150}],
        },
    )

    rng = random.Random(636_7)
    hr = [200] * 5 + [150 + rng.randint(-1, 1) for _ in range(5, 300)]
    _write(
        "spike_hr_t0",
        {
            "description": "the stream starts inside a spike: 5 s at 200 bpm, then 150",
            "detector": "spike",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr},
            "expected": [{"start_t": 0, "end_t": 4}],
        },
    )

    # Genuine hard start: power steps 100 -> 350 W at 120 s, HR climbs 6 bpm/s for 8 s and stays.
    rng = random.Random(636_8)
    power = [100 + rng.randint(-5, 5) for _ in range(120)] + [350 + rng.randint(-5, 5) for _ in range(120, 400)]
    hr = [100 + rng.randint(-1, 1) for _ in range(125)]
    hr += [100 + 6 * (t - 124) for t in range(125, 133)]
    hr += [150 + rng.randint(-1, 1) for _ in range(133, 400)]
    _write(
        "spike_hr_hard_start",
        {
            "description": "a fast HR rise after a power step is a real effort, not a spike",
            "detector": "spike",
            "field": "heartrate",
            "params": {},
            "series": {"hr": hr, "power": power},
            "expected": [],
        },
    )

    rng = random.Random(636_9)
    power = [220 + rng.randint(-10, 10) for _ in range(600)]
    for t in range(300, 304):
        power[t] = 1200
    _write(
        "spike_power_glitch",
        {
            "description": "4 s at 1200 W in a steady 220 W ride (FTP 250)",
            "detector": "spike",
            "field": "power",
            "params": {},
            "threshold_power": 250,
            "series": {"power": power},
            "expected": [{"start_t": 300, "end_t": 303}],
        },
    )

    rng = random.Random(636_10)
    power = [220 + rng.randint(-10, 10) for _ in range(600)]
    for t in range(300, 312):
        power[t] = 750 + rng.randint(-30, 30)
    _write(
        "spike_power_sprint",
        {
            "description": "a 12 s 750 W sprint (FTP 250) is longer than a power glitch - not flagged",
            "detector": "spike",
            "field": "power",
            "params": {},
            "threshold_power": 250,
            "series": {"power": power},
            "expected": [],
        },
    )


if __name__ == "__main__":
    cadence_lock_fixtures()
    hr_model_fixtures()
    spike_fixtures()
