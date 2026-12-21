import json
import math
from datetime import date, timedelta
from pathlib import Path

from django.test import SimpleTestCase

from .fixtures.decay.scenarios import build_scenarios
from .threshold_decay import (
    DecayCandidate,
    DecaySettings,
    ManualEntry,
    SanityCorroboration,
    decay_load_ratio,
    decay_target,
    simulate,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "decay"
JAVA_FIXTURES = (
    Path(__file__).resolve().parents[2] / "backend_java" / "src" / "test" / "resources" / "threshold-decay-fixtures"
)

DEFAULT_SETTINGS = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)


def _parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


class GoldenFixtureTests(SimpleTestCase):
    """expected.json is what backend_java's ThresholdDecayParityTest also checks against - a
    failure here after a deliberate change means regenerate.py, and the same change in
    ThresholdDecay.java."""

    def test_every_case_matches_the_golden_output(self):
        cases = json.loads((FIXTURES / "expected.json").read_text())["cases"]
        self.assertGreaterEqual(len(cases), 10)
        scenarios_by_name = {s["name"]: s for s in build_scenarios()}
        for case in cases:
            with self.subTest(name=case["name"]):
                scenario = scenarios_by_name[case["name"]]
                steps = simulate(
                    scenario["field"],
                    scenario["settings"],
                    scenario["seed_anchor_value"],
                    scenario["seed_anchor_date"],
                    scenario["seed_anchor_kind"],
                    scenario["candidates"],
                    scenario["manual_entries"],
                    scenario["load_by_day"],
                    scenario["start"],
                    scenario["end"],
                    corrections=scenario["corrections"],
                )
                actual = [
                    {
                        "value": s.value,
                        "kind": s.kind,
                        "activity_id": s.activity_id,
                        "effective_from": s.effective_from.isoformat(),
                        "current_from": s.current_from.isoformat(),
                    }
                    for s in steps
                ]
                self.assertEqual(actual, case["steps"])

    def test_java_copy_of_the_fixture_is_identical(self):
        if not JAVA_FIXTURES.exists():
            self.skipTest("backend_java not checked out alongside backend")
        self.assertEqual((JAVA_FIXTURES / "expected.json").read_bytes(), (FIXTURES / "expected.json").read_bytes())


class DecayCurveTests(SimpleTestCase):
    """Plan section 9.1's hand-written unit tests, trimmed to this slice's inputs (no histogram/
    load-filter/no-circularity cases - those need the real intensity histogram, deferred to the
    next #485 slice)."""

    def _flat_load(self, anchor: date, ratio: float, through: date) -> dict[date, float]:
        return {
            anchor + timedelta(days=i): (100.0 if i == 0 else 100.0 * ratio)
            for i in range(-5, (through - anchor).days + 5)
        }

    def _persistent_low_successor(self, anchor: date, value: float, through: date) -> list[DecayCandidate]:
        """A successor that never ages out of the trailing window, so `target` stays pinned to
        `floor` (the ratio/amplitude math) rather than falling through to the no-successor
        `A*(1-max_pct)` branch - see this slice's own fixtures/decay/scenarios.py for why a single
        fixed-date candidate isn't enough."""
        out = []
        d = anchor + timedelta(days=10)
        i = 0
        while d <= through:
            out.append(DecayCandidate(date=d, implied_value=value, activity_id=f"succ_{i}", accepted=True))
            d += timedelta(days=10)
            i += 1
        return out

    def test_decay_curve_matches_closed_form_at_t_14_28_56(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=60)
        load = self._flat_load(anchor, 1.0, end)
        candidates = self._persistent_low_successor(anchor, 200.0, end)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load, anchor, end)

        target = 260.0 * (1 - settings.min_pct / 100)
        decay_factor = math.exp(-1 / settings.tau_days)

        def value_on(d: date) -> float:
            value = 260.0
            for step in steps:
                if step.current_from <= d:
                    value = step.value
                else:
                    break
            return value

        for t in (14, 28, 56):
            closed_form = target + (260.0 - target) * decay_factor**t
            with self.subTest(t=t):
                self.assertAlmostEqual(
                    value_on(expiry - timedelta(days=1) + timedelta(days=t)), round(closed_form), delta=1
                )
        # Emissions only happen on a rounded-value change.
        values = [s.value for s in steps]
        self.assertEqual(values, sorted(set(values), reverse=True))

    def test_moving_target_continuity(self):
        """The 1.3 case: day-over-day change stays bounded even as the successor's own window
        membership comes and goes, moving the target - no cliff when it expires."""
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        successor_date = anchor + timedelta(days=settings.window_days + 1 + 10)
        end = successor_date + timedelta(days=settings.window_days + 30)
        load = self._flat_load(anchor, 0.0, end)
        candidates = [DecayCandidate(date=successor_date, implied_value=240.0, activity_id="succ", accepted=True)]
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load, anchor, end)

        max_step = (260.0 - 260.0 * (1 - settings.max_pct / 100)) * (1 - math.exp(-1 / settings.tau_days))
        for prev, curr in zip(steps, steps[1:], strict=False):
            with self.subTest(day=curr.current_from):
                self.assertLessEqual(abs(prev.value - curr.value), max_step + 1)

    def test_upward_reset_requires_at_least_the_current_rounded_value(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        mid = anchor + timedelta(days=settings.window_days + 1 + 50)
        load = self._flat_load(anchor, 0.0, mid + timedelta(days=5))
        current = simulate("ftp", settings, 260.0, anchor, "measured", [], [], load, anchor, mid)[-1].value

        fails = DecayCandidate(date=mid + timedelta(days=1), implied_value=current - 1, activity_id="fail")
        passes = DecayCandidate(date=mid + timedelta(days=1), implied_value=current, activity_id="pass")
        end = mid + timedelta(days=1)

        fail_steps = simulate("ftp", settings, 260.0, anchor, "measured", [fails], [], load, anchor, end)
        pass_steps = simulate("ftp", settings, 260.0, anchor, "measured", [passes], [], load, anchor, end)

        self.assertEqual(fail_steps[-1].kind, "decayed")
        self.assertEqual(pass_steps[-1].kind, "measured")
        self.assertEqual(pass_steps[-1].activity_id, "pass")

    def test_manual_entry_resets_even_when_lower(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        mid = anchor + timedelta(days=settings.window_days + 1 + 50)
        load = self._flat_load(anchor, 0.0, mid + timedelta(days=5))
        current = simulate("ftp", settings, 260.0, anchor, "measured", [], [], load, anchor, mid)[-1].value
        self.assertLess(current, 260.0)

        manual = ManualEntry(date=mid + timedelta(days=1), value=current - 10)
        steps = simulate(
            "ftp", settings, 260.0, anchor, "measured", [], [manual], load, anchor, mid + timedelta(days=1)
        )
        self.assertEqual(steps[-1].kind, "manual")
        self.assertEqual(steps[-1].value, current - 10)

    def test_never_eases_upward_when_load_recovers(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=60)
        load = self._flat_load(anchor, 0.0, end)
        baseline_steps = simulate("ftp", settings, 260.0, anchor, "measured", [], [], load, anchor, end)
        values = [s.value for s in baseline_steps]
        # Never increases once decay has started.
        self.assertEqual(values, sorted(values, reverse=True))

        # Load fully recovers (ratio back to 1) a week before the end - floor rises above v, but v
        # must not follow it upward.
        recovered = dict(load)
        for i in range(53, 61):
            recovered[anchor + timedelta(days=i)] = 100.0
        recovered_steps = simulate("ftp", settings, 260.0, anchor, "measured", [], [], recovered, anchor, end)
        self.assertLessEqual(recovered_steps[-1].value, baseline_steps[-1].value + 0.0001)

    def test_no_successor_target_is_anchor_times_one_minus_max_pct(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=400)
        load = self._flat_load(anchor, 0.0, end)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", [], [], load, anchor, end)
        self.assertEqual(steps[-1].value, round(260.0 * (1 - settings.max_pct / 100)))

    def test_load_ratio_clamp_and_amplitude(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=400)
        # A persistent low successor pins `target` to the ratio/amplitude-driven `floor` in every
        # case below, rather than letting it fall through to the no-successor `A*(1-max_pct)`
        # branch (which doesn't depend on ratio at all).
        candidates = self._persistent_low_successor(anchor, 200.0, end)

        # ratio > 1 clamps to 1 -> exactly min_pct (260 W -> 252.2, not 260).
        load_over = self._flat_load(anchor, 2.0, end)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load_over, anchor, end)
        self.assertEqual(steps[-1].value, round(260.0 * (1 - settings.min_pct / 100)))

        # ratio 0 -> max_pct.
        load_zero = self._flat_load(anchor, 0.0, end)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load_zero, anchor, end)
        self.assertEqual(steps[-1].value, round(260.0 * (1 - settings.max_pct / 100)))

        # L(a) < 1 -> ratio treated as 1 (min_pct), even though L(d) alone would suggest otherwise.
        load_tiny_anchor = dict(load_zero)
        load_tiny_anchor[anchor] = 0.5
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load_tiny_anchor, anchor, end)
        self.assertEqual(steps[-1].value, round(260.0 * (1 - settings.min_pct / 100)))

        # min_pct = 0 reproduces "no decay with maintained load".
        no_min_settings = DecaySettings(
            window_days=112, sanity_pct=50, tau_days=25, min_pct=0, max_pct=12, enabled=True
        )
        load_maintained = self._flat_load(anchor, 1.0, end)
        steps = simulate(
            "ftp", no_min_settings, 260.0, anchor, "measured", candidates, [], load_maintained, anchor, end
        )
        self.assertEqual(steps, [])

    def test_minimum_drift_with_maintained_load(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=60)
        load = self._flat_load(anchor, 1.0, end)
        candidates = self._persistent_low_successor(anchor, 200.0, end)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", candidates, [], load, anchor, end)

        def value_on(d: date) -> float:
            value = 260.0
            for s in steps:
                if s.current_from <= d:
                    value = s.value
                else:
                    break
            return value

        base = expiry - timedelta(days=1)
        self.assertEqual(value_on(base + timedelta(days=14)), 257.0)
        self.assertEqual(value_on(base + timedelta(days=28)), 255.0)
        self.assertEqual(value_on(base + timedelta(days=56)), 253.0)

    def test_pace_decays_slower_and_floors_correctly(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=settings.window_days + 1)
        end = expiry + timedelta(days=400)
        load = self._flat_load(anchor, 0.0, end)
        steps = simulate("threshold_pace", settings, 240.0, anchor, "measured", [], [], load, anchor, end)
        values = [s.value for s in steps]
        self.assertEqual(values, sorted(values))  # non-decreasing in seconds
        self.assertEqual(steps[-1].value, 273.0)  # 240 / 0.88 = 272.7 -> 273

    def test_disabled_mode_reproduces_successor_takeover_shape(self):
        settings = DecaySettings(window_days=30, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=False)
        anchor = date(2026, 1, 1)
        later = DecayCandidate(date=anchor + timedelta(days=5), implied_value=240.0, activity_id="act_b")
        end = anchor + timedelta(days=settings.window_days + 5)
        steps = simulate("ftp", settings, 260.0, anchor, "measured", [later], [], {}, anchor, end)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].kind, "measured")
        self.assertEqual(steps[0].value, 240.0)
        self.assertEqual(steps[0].activity_id, "act_b")
        self.assertEqual(steps[0].effective_from, later.date)

    def test_manual_anchor_before_expiry_not_replaced_by_lower_later_candidate(self):
        """The 1.1 regression, re-proven at the pure-function level."""
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        manual_date = date(2026, 1, 1)
        manual = ManualEntry(date=manual_date, value=250.0)
        lower = DecayCandidate(date=manual_date + timedelta(days=5), implied_value=230.0, activity_id="low")
        end = manual_date + timedelta(days=30)
        steps = simulate("ftp", settings, None, None, None, [lower], [manual], {}, manual_date, end)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].kind, "manual")
        self.assertEqual(steps[0].value, 250.0)

    def test_cold_start_with_no_seed_anchor(self):
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        start = date(2026, 1, 1)
        candidate = DecayCandidate(date=start + timedelta(days=3), implied_value=200.0, activity_id="first")
        steps = simulate("ftp", settings, None, None, None, [candidate], [], {}, start, start + timedelta(days=10))
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].kind, "measured")

    def test_seed_v_value_resumes_from_an_already_decayed_value_not_the_anchor(self):
        """The slice-3 extension: resuming a suffix well after the anchor's own date (e.g. the
        daily job, resuming from "the day after the latest row's current_from") must continue
        decaying from that row's own value, not jump back up to the anchor."""
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        anchor_date = date(2026, 1, 1)
        expiry = anchor_date + timedelta(days=settings.window_days + 1)
        # First, run the whole thing in one pass to find out what v would be at some later day.
        full_end = expiry + timedelta(days=30)
        load = {anchor_date + timedelta(days=i): 0.0 for i in range(-5, 400)}
        load[anchor_date] = 100.0
        full = simulate("ftp", settings, 260.0, anchor_date, "measured", [], [], load, anchor_date, full_end)
        resume_from = full[-1].current_from
        already_decayed_value = full[-1].value
        self.assertLess(already_decayed_value, 260.0)

        # Resuming from the day after, seeded with that already-decayed value (not 260), must
        # continue the SAME trajectory a continuous one-pass run would have taken.
        resume_start = resume_from + timedelta(days=1)
        resume_end = full_end + timedelta(days=20)
        resumed = simulate(
            "ftp",
            settings,
            260.0,
            anchor_date,
            "measured",
            [],
            [],
            load,
            resume_start,
            resume_end,
            seed_v_value=already_decayed_value,
        )
        one_pass = simulate("ftp", settings, 260.0, anchor_date, "measured", [], [], load, anchor_date, resume_end)

        def value_on(steps, d, initial):
            value = initial
            for s in steps:
                if s.current_from <= d:
                    value = s.value
                else:
                    break
            return value

        self.assertEqual(value_on(resumed, resume_end, already_decayed_value), value_on(one_pass, resume_end, 260.0))

        # Without the seed_v_value fix, resuming would incorrectly restart from the anchor (260).
        wrong_resume = simulate("ftp", settings, 260.0, anchor_date, "measured", [], [], load, resume_start, resume_end)
        self.assertNotEqual(wrong_resume[0].value, resumed[0].value)

    def test_already_recorded_manual_entry_suppresses_without_duplicating_a_step(self):
        """The slice-3 extension: a manual entry whose ledger row already exists (because it's
        outside this particular resimulation's own trigger) must still protect against a lower
        later candidate (1.1), but must not produce a second Step for itself."""
        settings = DecaySettings(window_days=112, sanity_pct=50, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        manual_date = date(2026, 1, 1)
        manual = ManualEntry(date=manual_date, value=250.0, already_recorded=True)
        lower = DecayCandidate(date=manual_date + timedelta(days=5), implied_value=230.0, activity_id="low")
        end = manual_date + timedelta(days=30)
        steps = simulate("ftp", settings, None, None, None, [lower], [manual], {}, manual_date, end)
        # No Step at all - the manual entry isn't re-emitted, and the lower candidate correctly
        # fails the upward-reset test against it, so nothing changes.
        self.assertEqual(steps, [])


class DecayPrimitiveTests(SimpleTestCase):
    """The shared primitives `decay_load_ratio`/`decay_target`: the native-boundary versions of
    the ratio/target math `_simulate_enabled` keeps inline for its per-day loop, added for
    threshold_history.upcoming_drop's and the summary's once-per-call projections (issue #485)."""

    def test_decay_load_ratio_is_today_over_anchor(self):
        anchor = date(2026, 1, 1)
        as_of = anchor + timedelta(days=30)
        self.assertEqual(decay_load_ratio({anchor: 100.0, as_of: 50.0}, anchor, as_of), 0.5)

    def test_decay_load_ratio_clamps_to_the_unit_interval(self):
        anchor = date(2026, 1, 1)
        as_of = anchor + timedelta(days=30)
        self.assertEqual(decay_load_ratio({anchor: 100.0, as_of: 250.0}, anchor, as_of), 1.0)
        self.assertEqual(decay_load_ratio({anchor: 100.0, as_of: -5.0}, anchor, as_of), 0.0)

    def test_decay_load_ratio_is_one_with_no_baseline_load_at_the_anchor(self):
        # Open question 3: L(a) < 1 -> ratio 1.0, whatever today's load says - including a
        # missing anchor day (load 0.0 < 1).
        anchor = date(2026, 1, 1)
        as_of = anchor + timedelta(days=30)
        self.assertEqual(decay_load_ratio({anchor: 0.5, as_of: 0.0}, anchor, as_of), 1.0)
        self.assertEqual(decay_load_ratio({as_of: 50.0}, anchor, as_of), 1.0)

    def test_decay_load_ratio_missing_today_is_zero(self):
        anchor = date(2026, 1, 1)
        as_of = anchor + timedelta(days=30)
        self.assertEqual(decay_load_ratio({anchor: 100.0}, anchor, as_of), 0.0)

    def test_decay_target_successor_above_floor_wins(self):
        # ratio 1 -> amplitude exactly min_pct (3) -> floor 260 * 0.97 = 252.2; the successor
        # (255) is above it, so it survives.
        self.assertEqual(decay_target("ftp", 260.0, 255.0, 1.0, DEFAULT_SETTINGS), 255.0)

    def test_decay_target_successor_below_floor_is_clamped_to_the_floor(self):
        self.assertEqual(decay_target("ftp", 260.0, 200.0, 1.0, DEFAULT_SETTINGS), 260.0 * (1 - 3 / 100))

    def test_decay_target_floor_tracks_the_ratio_amplitude(self):
        # A far-below successor keeps the floor in charge, exposing the ratio -> amplitude map:
        # min_pct + (max_pct - min_pct) * (1 - ratio).
        self.assertEqual(decay_target("ftp", 260.0, 100.0, 1.0, DEFAULT_SETTINGS), 260.0 * (1 - 3 / 100))
        self.assertEqual(decay_target("ftp", 260.0, 100.0, 0.5, DEFAULT_SETTINGS), 260.0 * (1 - 7.5 / 100))
        self.assertEqual(decay_target("ftp", 260.0, 100.0, 0.0, DEFAULT_SETTINGS), 260.0 * (1 - 12 / 100))

    def test_decay_target_no_successor_is_the_max_pct_floor_regardless_of_ratio(self):
        # The day loop's own no-successor fallback: full max_pct amplitude, ratio ignored.
        self.assertEqual(decay_target("ftp", 260.0, None, 1.0, DEFAULT_SETTINGS), 260.0 * (1 - 12 / 100))
        self.assertEqual(decay_target("ftp", 260.0, None, 0.5, DEFAULT_SETTINGS), 260.0 * (1 - 12 / 100))

    def test_decay_target_clamps_an_out_of_range_ratio(self):
        # The day loop's ratio is always in [0, 1]; decay_target clamps too, so an out-of-range
        # caller can't push the floor above the anchor (which would ease a threshold upwards -
        # or, for pace, faster). A far-below successor keeps the floor in charge so the clamp
        # shows through.
        self.assertEqual(
            decay_target("ftp", 260.0, 100.0, 1.5, DEFAULT_SETTINGS),
            decay_target("ftp", 260.0, 100.0, 1.0, DEFAULT_SETTINGS),
        )
        self.assertEqual(
            decay_target("ftp", 260.0, 100.0, -0.5, DEFAULT_SETTINGS),
            decay_target("ftp", 260.0, 100.0, 0.0, DEFAULT_SETTINGS),
        )
        # Unclamped, ratio=1.5 would floor pace at 240/1.015 - FASTER than the anchor; clamped
        # it stays at the min_pct floor, slower.
        self.assertAlmostEqual(
            decay_target("threshold_pace", 240.0, 300.0, 1.5, DEFAULT_SETTINGS), 240.0 / (1 - 3 / 100)
        )

    def test_decay_target_zero_successor_counts_as_no_successor(self):
        # No real candidate can imply 0, and `dict.get(key, 0.0)` is the natural "not found"
        # idiom - so 0.0 takes the no-successor fallback on every field instead of dividing by
        # zero in `_to_effort` for threshold_pace.
        self.assertEqual(decay_target("ftp", 260.0, 0.0, 1.0, DEFAULT_SETTINGS), 260.0 * (1 - 12 / 100))
        self.assertAlmostEqual(
            decay_target("threshold_pace", 240.0, 0.0, 1.0, DEFAULT_SETTINGS), 240.0 / (1 - 12 / 100)
        )

    def test_decay_target_pace_comes_out_slower_never_faster(self):
        # The effort-space conversion (1/value) means the floor is anchor / (1 - amplitude/100)
        # seconds/km - SLOWER than the anchor. A native-space `anchor * (1 - amplitude/100)`
        # would have eased the pace faster, which is wrong. A far-slower successor keeps the
        # floor in charge so the ratio -> amplitude map shows through.
        self.assertAlmostEqual(
            decay_target("threshold_pace", 240.0, 300.0, 1.0, DEFAULT_SETTINGS), 240.0 / (1 - 3 / 100)
        )
        self.assertAlmostEqual(
            decay_target("threshold_pace", 240.0, 300.0, 0.0, DEFAULT_SETTINGS), 240.0 / (1 - 12 / 100)
        )
        # No successor at all: the day loop's own fallback (max_pct, ratio ignored) - still
        # slower than the anchor.
        self.assertAlmostEqual(
            decay_target("threshold_pace", 240.0, None, 1.0, DEFAULT_SETTINGS), 240.0 / (1 - 12 / 100)
        )
        # A better successor (faster pace) wins outright.
        self.assertAlmostEqual(decay_target("threshold_pace", 240.0, 230.0, 1.0, DEFAULT_SETTINGS), 230.0)

    def test_decay_target_matches_the_day_loops_own_target(self):
        # The primitives must agree with what `_simulate_enabled`'s inline math actually drives
        # v towards: flat load at ratio r, and after enough days v sits on round(target). Every
        # branch of the target formula is covered - no successor (the fallback in charge), a
        # far-below successor (the floor in charge), and an above-floor successor (the successor
        # in charge) - so a tuning change to either copy's formula desyncs here.
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=DEFAULT_SETTINGS.window_days + 1)
        end = expiry + timedelta(days=400)
        for ratio in (0.0, 0.25, 1.0):
            for successor in (None, 200.0, 255.0):
                with self.subTest(ratio=ratio, successor=successor):
                    load = {
                        anchor + timedelta(days=i): (100.0 if i == 0 else 100.0 * ratio)
                        for i in range(-5, (end - anchor).days + 5)
                    }
                    if successor is None:
                        candidates = []
                    else:
                        candidates = [
                            DecayCandidate(
                                date=anchor + timedelta(days=10 * i),
                                implied_value=successor,
                                activity_id=f"succ_{i}",
                                accepted=True,
                            )
                            for i in range(1, 53)
                        ]
                    steps = simulate(
                        "ftp", DEFAULT_SETTINGS, 260.0, anchor, "measured", candidates, [], load, anchor, end
                    )
                    self.assertEqual(
                        steps[-1].value, round(decay_target("ftp", 260.0, successor, ratio, DEFAULT_SETTINGS))
                    )

    def test_decay_target_matches_the_day_loops_own_target_for_pace(self):
        # Same cross-check as test_decay_target_matches_the_day_loops_own_target, but for
        # threshold_pace - the one field with a non-trivial effort conversion (1/value), exactly
        # where a desync in the native<->effort boundary would hide. 300 (slower than the 240
        # anchor) keeps the floor in charge; 245 (also slower than the anchor, so no upward
        # reset) still beats the floor, so the successor takes over instead.
        anchor = date(2026, 1, 1)
        expiry = anchor + timedelta(days=DEFAULT_SETTINGS.window_days + 1)
        end = expiry + timedelta(days=400)
        for ratio in (0.0, 1.0):
            for successor in (None, 300.0, 245.0):
                with self.subTest(ratio=ratio, successor=successor):
                    load = {
                        anchor + timedelta(days=i): (100.0 if i == 0 else 100.0 * ratio)
                        for i in range(-5, (end - anchor).days + 5)
                    }
                    if successor is None:
                        candidates = []
                    else:
                        candidates = [
                            DecayCandidate(
                                date=anchor + timedelta(days=10 * i),
                                implied_value=successor,
                                activity_id=f"succ_{i}",
                                accepted=True,
                            )
                            for i in range(1, 53)
                        ]
                    steps = simulate(
                        "threshold_pace", DEFAULT_SETTINGS, 240.0, anchor, "measured", candidates, [], load, anchor, end
                    )
                    self.assertEqual(
                        steps[-1].value,
                        round(decay_target("threshold_pace", 240.0, successor, ratio, DEFAULT_SETTINGS)),
                    )


class SanityCorroborationTests(SimpleTestCase):
    """Issue #631. Mirrors the Java SanityCorroborationTest, plus ThresholdDecayTest's two #631 cases."""

    D = date(2026, 1, 1)

    def test_needs_two_other_agreeing_efforts_in_the_window(self):
        c = SanityCorroboration(112, 30)
        c.add(self.D, 190)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 209, 59.0, False))
        c.add(self.D + timedelta(days=1), 200)
        self.assertTrue(c.corroborates_upward(self.D + timedelta(days=2), 209, 59.0, False))

    def test_ignores_efforts_outside_the_band_of_the_candidate(self):
        c = SanityCorroboration(112, 30)
        c.add(self.D, 59)
        c.add(self.D, 100)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 209, 59.0, False))

    def test_agreement_is_measured_against_the_lower_value(self):
        # 80 W is 23.5% of 340 W but 31% of 260 W - outside a 30% band, whichever is the candidate.
        c = SanityCorroboration(112, 30)
        c.add(self.D, 260)
        c.add(self.D, 260)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 340, 200.0, False))
        c = SanityCorroboration(112, 30)
        c.add(self.D, 340)
        c.add(self.D, 340)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 260, 200.0, False))

    def test_forgets_efforts_that_have_left_the_window(self):
        c = SanityCorroboration(10, 30)
        c.add(self.D, 200)
        c.add(self.D + timedelta(days=1), 200)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=10), 209, 59.0, False))

    def test_never_corroborates_downward(self):
        c = SanityCorroboration(112, 30)
        c.add(self.D, 100)
        c.add(self.D, 100)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 100, 250.0, False))

    def test_upward_means_faster_for_pace(self):
        c = SanityCorroboration(112, 30)
        c.add(self.D, 270)
        c.add(self.D, 275)
        self.assertTrue(c.corroborates_upward(self.D + timedelta(days=1), 272, 420.0, True))
        c.add(self.D, 600)
        c.add(self.D, 610)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 605, 420.0, True))

    def test_no_reference_means_nothing_to_corroborate(self):
        c = SanityCorroboration(112, 30)
        c.add(self.D, 200)
        c.add(self.D, 200)
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 200, None, False))
        self.assertFalse(c.corroborates_upward(self.D + timedelta(days=1), 200, 0, False))

    def _simulate(self, start):
        settings = DecaySettings(window_days=112, sanity_pct=30, tau_days=25, min_pct=3, max_pct=12, enabled=True)
        end = self.D + timedelta(days=20)
        candidates = [
            DecayCandidate(date=self.D + timedelta(days=10), implied_value=190.0, activity_id="r1", accepted=False),
            DecayCandidate(date=self.D + timedelta(days=12), implied_value=200.0, activity_id="r2", accepted=False),
            DecayCandidate(date=self.D + timedelta(days=14), implied_value=209.0, activity_id="r3", accepted=False),
        ]
        load = {self.D + timedelta(days=i): 100.0 for i in range(-5, 30)}
        return simulate("ftp", settings, 59.0, self.D, "measured", candidates, [], load, start, end)

    def test_decay_corroborated_upward_outliers_escape_a_junk_low_anchor(self):
        steps = self._simulate(self.D + timedelta(days=1))
        self.assertEqual([s.activity_id for s in steps], ["r3"])
        self.assertEqual(steps[0].value, 209.0)
        self.assertEqual(steps[0].kind, "measured")

    def test_decay_corroboration_sees_candidates_from_before_the_replay_start(self):
        steps = self._simulate(self.D + timedelta(days=13))
        self.assertEqual([s.activity_id for s in steps], ["r3"])


class ResumeMatchesReplayTests(SimpleTestCase):
    """Issue #732: a ledger extended one day at a time must equal a full replay of the same inputs.
    Mirrors backend_java's ThresholdDecayTest."""

    SETTINGS = DecaySettings(window_days=112, sanity_pct=50, tau_days=28, min_pct=3, max_pct=12, enabled=True)
    DAY0 = date(2026, 1, 1)

    def _day(self, n):
        return self.DAY0 + timedelta(days=n)

    def _load(self, _anchor_value, anchor_date):
        """Full load up to day 150, then half - measured from the anchor's own date only."""
        return {self._day(n): 50.0 if n < 150 else 25.0 for n in range((anchor_date - self.DAY0).days, 400)}

    def _assert_daily_equals_replay(self, field, candidates):
        replay = simulate(
            field, self.SETTINGS, None, None, None, candidates, [], {}, self._day(0), self._day(330),
            load_for_anchor=self._load,
        )  # fmt: skip
        ledger = []
        for n in range(331):
            today = self._day(n)
            anchor = next((s for s in reversed(ledger) if s.kind == "measured"), None)
            ledger += simulate(
                field,
                self.SETTINGS,
                anchor.value if anchor else None,
                anchor.effective_from if anchor else None,
                anchor.kind if anchor else None,
                [c for c in candidates if c.date <= today and (anchor is None or c.date > anchor.effective_from)],
                [],
                {},
                anchor.effective_from + timedelta(days=1) if anchor else today,
                today,
                seed_v_value=ledger[-1].value if ledger else None,
                load_for_anchor=self._load,
                emit_from=today,
            )
        self.assertEqual(ledger, replay)
        self.assertIn("decayed", {s.kind for s in replay})
        return replay

    def test_with_recurring_successors(self):
        candidates = [DecayCandidate(self._day(10), 330, "anchor")]
        candidates += [DecayCandidate(self._day(n), 300, f"s{n}") for n in range(17, 330, 7)]
        self._assert_daily_equals_replay("critical_run_power", candidates)

    def test_pace_with_an_upward_reset_mid_decay(self):
        candidates = [DecayCandidate(self._day(0), 240, "anchor"), DecayCandidate(self._day(170), 241, "reset")]
        candidates += [DecayCandidate(self._day(n), 262, f"s{n}") for n in range(7, 330, 9)]
        replay = self._assert_daily_equals_replay("threshold_pace", candidates)
        self.assertEqual([s.activity_id for s in replay if s.kind == "measured"], ["anchor", "reset"])

    def test_the_issues_own_fixture(self):
        candidates = [
            DecayCandidate(self._day(10), 330, "old"),
            DecayCandidate(self._day(265), 270, "recent"),
            DecayCandidate(self._day(285), 268, "later"),
        ]
        self._assert_daily_equals_replay("critical_run_power", candidates)

    def test_a_ledger_already_below_the_replayed_value_does_not_rise(self):
        candidates = [DecayCandidate(self._day(n), 320, f"s{n}") for n in range(7, 200, 7)]
        steps = simulate(
            "ftp", self.SETTINGS, 330, self._day(0), "measured", candidates, [], {}, self._day(1), self._day(200),
            seed_v_value=300, load_for_anchor=self._load, emit_from=self._day(195),
        )  # fmt: skip
        self.assertTrue(all(s.value <= 300 or s.kind == "measured" for s in steps))
