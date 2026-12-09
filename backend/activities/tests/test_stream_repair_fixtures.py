"""Issue #636 (part 2): runs propose() over the shared JSON fixtures in fixtures/stream_repair/ -
the same files backend_java's StreamRepairFixturesTest reads, so the two backends are held to
identical inputs and output. Pure computation (conftest.py's `unit` bucket). See
fixtures/stream_repair/generate.py for how they were built."""

import json
from pathlib import Path

import pytest

from ..hr_model_detection import HrModel
from ..stream_repair_proposal import propose

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "stream_repair"
FIXTURES = sorted(FIXTURE_DIR.glob("*.json"))


def _series(values):
    return {t: v for t, v in enumerate(values or []) if v is not None}


def test_fixtures_exist():
    assert FIXTURES, f"no fixtures in {FIXTURE_DIR} - run generate.py"


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_propose_matches_fixture(path):
    fixture = json.loads(path.read_text())
    model = HrModel(**fixture["model"]) if fixture["model"] else None

    result = propose(
        _series(fixture["series"]),
        _series(fixture["power"]) or None,
        [tuple(s) for s in fixture["segments"]],
        model,
        fixture["method"],
        fixture["interpolate_max_s"],
        fixture["low"],
        fixture["high"],
    )

    actual = [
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
    assert actual == fixture["expected"], fixture["description"]
