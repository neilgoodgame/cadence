"""Issue #636 (part 2): regenerates the shared repair-proposal fixtures in this directory.

Each fixture is {description, series, power, segments, model, method, interpolate_max_s, low, high,
expected}. Series are arrays indexed by second (null = no reading). The *inputs* are built by hand
here; `expected` is the output of stream_repair_proposal.propose at the time they were written,
after the semantics were checked by hand against the unit tests (test_stream_repair_proposal_unit.py).
They exist to hold the two backends to identical output - above all the rounding of exact halves,
where Python's round() and Java's Math.round differ.

The JSON files are copied verbatim to backend_java/src/test/resources/stream-repair-fixtures/, and
StreamRepairFixturesTest asserts the copies are byte-identical:

    cd backend && uv run python activities/tests/fixtures/stream_repair/generate.py
    cp activities/tests/fixtures/stream_repair/*.json ../backend_java/src/test/resources/stream-repair-fixtures/
"""

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parents[3]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from activities.hr_model_detection import HrModel  # noqa: E402
from activities.stream_repair_proposal import propose  # noqa: E402

MODEL = {
    "a": 60.0,
    "b": 0.4,
    "c": 0.0,
    "tau_s": 1,
    "r2": 0.9,
    "rmse_bpm": 2.0,
    "n_samples": 1000,
    "fit_source": "activity",
}


def _dict(values: list[int | None]) -> dict[int, int]:
    return {t: v for t, v in enumerate(values) if v is not None}


def _write(name: str, fixture: dict) -> None:
    series, power = _dict(fixture["series"]), _dict(fixture["power"]) if fixture["power"] else None
    model = HrModel(**fixture["model"]) if fixture["model"] else None
    segments = [tuple(s) for s in fixture["segments"]]
    result = propose(
        series, power, segments, model, fixture["method"], fixture["interpolate_max_s"], fixture["low"], fixture["high"]
    )
    fixture["expected"] = [
        {
            "start_t": r.start_t,
            "end_t": r.end_t,
            "method_used": r.method_used,
            "fallback": r.fallback,
            "anchors": {"left": r.anchor_left, "right": r.anchor_right},
            "proposed": r.proposed,
            "mean_delta": r.mean_delta,
            "max_abs_delta": r.max_abs_delta,
        }
        for r in result
    ]
    (HERE / f"{name}.json").write_text(json.dumps(fixture, separators=(",", ":")) + "\n")


def _base(description: str, **kwargs) -> dict:
    return {
        "description": description,
        "power": None,
        "model": None,
        "method": "auto",
        "interpolate_max_s": 30,
        "low": 40,
        "high": 210,
        **kwargs,
    }


def main() -> None:
    gap = [100] * 100 + [None] * 100 + [200] * 100
    _write(
        "interpolate_ramp", _base("a 100 s gap between plateaus of 100 and 200 bpm", series=gap, segments=[[100, 199]])
    )

    start = [None] * 5 + [150 + (t % 3) for t in range(5, 60)]
    _write(
        "interpolate_start_of_stream",
        _base(
            "a stretch at t = 0 is held at the median of the first trusted seconds",
            series=start,
            segments=[[0, 4]],
            method="interpolate",
        ),
    )

    halves = [100] * 10 + [None] + [101] * 19 + [None] + [102] * 10
    _write(
        "rounding_half_to_even",
        _base(
            "exact halves (100.5 and 101.5) round to even, as Python does",
            series=halves,
            segments=[[10, 10], [30, 30]],
            method="interpolate",
        ),
    )

    power = [100 + t for t in range(400)]
    model_series = [None if 150 <= t < 250 else round(60 + 0.4 * (100 + t - 1) + 10) for t in range(400)]
    _write(
        "model_blend",
        _base(
            "a 100 s block filled from the model, shifted to meet both anchors",
            series=model_series,
            power=power,
            model=MODEL,
            segments=[[150, 249]],
        ),
    )

    clamp_power = [100] * 100 + [300] * 60 + [100] * 140
    clamp_series = [None if 100 <= t < 160 else 100 for t in range(300)]
    clamp_model = {**MODEL, "a": 0.0, "b": 1.0}
    _write(
        "model_clamped",
        _base(
            "a model fill above the heart rate ceiling is clamped",
            series=clamp_series,
            power=clamp_power,
            model=clamp_model,
            segments=[[100, 159]],
            high=190,
        ),
    )

    auto_series = [None if 100 <= t < 130 or 200 <= t < 229 else 140 for t in range(300)]
    _write(
        "auto_limit",
        _base(
            "auto: a 30 s stretch uses the model, a 29 s stretch interpolates",
            series=auto_series,
            power=[200] * 300,
            model=MODEL,
            segments=[[100, 129], [200, 228]],
        ),
    )

    _write(
        "auto_no_power",
        _base(
            "auto with no power falls back to interpolation",
            series=[None if 80 <= t < 120 else 120 for t in range(200)],
            segments=[[80, 119]],
        ),
    )


if __name__ == "__main__":
    main()
