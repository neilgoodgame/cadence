"""Issue #636 (part 1): runs each detector over the shared JSON fixtures in
fixtures/stream_flags/ - the same files backend_java's StreamFlagFixturesTest reads, so the two
backends are held to identical inputs and expected segments. Pure computation (no DB), so these
land in conftest.py's `unit` bucket. See fixtures/stream_flags/generate.py for how each fixture
was built."""

import json
from pathlib import Path

import pytest

from .. import hr_model_detection
from ..cadence_lock_detection import detect_cadence_lock
from ..spike_detection import detect_spikes

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "stream_flags"
FIXTURES = sorted(FIXTURE_DIR.glob("*.json"))


def _series(values: list[int | None] | None) -> dict[int, int]:
    return {t: v for t, v in enumerate(values or []) if v is not None}


def _run(fixture: dict) -> list[dict]:
    series = fixture["series"]
    hr, cadence, power = _series(series.get("hr")), _series(series.get("cadence")), _series(series.get("power"))
    detector = fixture["detector"]
    if detector == "cadence_lock":
        return [
            {"start_t": r.start_t, "end_t": r.end_t, "multiplier": r.multiplier}
            for r in detect_cadence_lock(hr, cadence)
        ]
    if detector == "hr_model":
        # Seconds the other detectors flagged, which the service keeps out of the fit.
        exclude = {t for start, end in fixture.get("exclude", []) for t in range(start, end + 1)}
        model = hr_model_detection.fit_activity(hr, power, exclude)
        assert hr_model_detection.is_trustworthy(model), model
        return [
            {"start_t": r.start_t, "end_t": r.end_t}
            for r in hr_model_detection.detect_model_residuals(hr, power, model)
        ]
    if detector == "spike":
        field = fixture["field"]
        primary = hr if field == "heartrate" else power
        grace_power = (power or None) if field == "heartrate" else None
        runs = detect_spikes(primary, field, power=grace_power, threshold_power=fixture.get("threshold_power"))
        return [{"start_t": r.start_t, "end_t": r.end_t} for r in runs]
    raise AssertionError(f"unknown detector {detector}")


def test_fixtures_exist():
    assert FIXTURES, f"no fixtures in {FIXTURE_DIR} - run generate.py"


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_detector_matches_fixture(path):
    fixture = json.loads(path.read_text())
    assert _run(fixture) == fixture["expected"], fixture["description"]
