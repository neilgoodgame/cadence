"""Pure day-by-day threshold decay simulation (issue #485, slice 1 of the threshold-decay plan
at docs/plans/threshold-decay.md). Gives a threshold value a gradual decay curve once its
anchoring evidence ages out of the trailing window, instead of the cliff `threshold_history.py`'s
`current_window_value`/`replay_full_history` produce today when a better-but-now-stale candidate
simply falls out of the window and the next-best one (however much lower) takes over immediately.

Pure/read-only, no ORM - unit-testable with no database, mirroring `TssCalculator`'s static shape
(see `backend_java/.../athletes/ThresholdDecay.java`). Everything here operates on plain inputs
the caller already has; wiring this into ingest/manual-edit/refresh/rebuild, the intensity
histogram that would produce `load_by_day` for real, and the daily cron job that would call this
for every athlete are all deferred to a follow-up slice - see the plan doc's "explicitly out of
scope" list.

All arithmetic happens in **effort units** (`e = 1/value` for `threshold_pace`, since a lower
pace is the improvement there; `e = value` for every other field, where higher is the
improvement) rather than native units, so the single recurrence below doesn't need a field-
specific branch: "higher effort is always better" holds uniformly, including for the `x >=
round(v)` upward-reset test and the `min(v, ...)` "never eases upward" clamp. Native units (watts,
or whole seconds/km for pace) are only ever used at the boundary - inputs and `Step.value`.

**The `start`/seed contract**: `start` must be no later than `seed_anchor_date +
settings.window_days + 1` (the anchor's own expiry) - i.e. `v` has not yet started decaying away
from the seed anchor's value by the time `start` is reached. In practice every caller passes
`start == seed_anchor_date` (resuming right at the anchor that's already on file) or an earlier
date (a cold start with no prior anchor, `seed_anchor_value=None`). `candidates`/`manual_entries`
must NOT include whatever activity/edit already produced the seed anchor itself - only genuinely
new evidence the caller hasn't already folded into the seed. They should, however, include
anything from up to `settings.window_days` before `start` that's still within the trailing window,
so the day loop's own sliding-window successor tracking (see `DecayCandidate`) starts correctly
populated rather than empty.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

# Pace is seconds/km - a lower value is the improvement, the opposite of every other field (same
# distinction threshold_history.py's own LOWER_IS_BETTER draws) - but here it only ever matters
# for the effort-unit conversion, not as a separate comparison branch (see module docstring).
_PACE_FIELD = "threshold_pace"

MEASURED = "measured"
MANUAL = "manual"
DECAYED = "decayed"

# (anchor value in native units, anchor date) -> the load series measured against that anchor.
LoadForAnchor = Callable[[float, date], dict[date, float]]


@dataclass(frozen=True)
class DecaySettings:
    """The athlete's decay parameters - a plain value object with no validation of its own.
    `min_pct <= max_pct` (swapped values invert the amplitude: maintained load would decay
    most, no load least) and `tau_days > 0` are enforced at the settings boundary instead
    (issue #485's settings exposure, validated against the merged result), so both backends'
    types stay check-free mirrors of each other."""

    window_days: int
    sanity_pct: int
    tau_days: float
    min_pct: float
    max_pct: float
    enabled: bool


@dataclass(frozen=True)
class DecayCandidate:
    """A qualifying activity's implied value for `field` on `date` - native units, already
    rounded (as `threshold_history._implied_value_detail` already does). `accepted` bypasses the
    sanity band, mirroring `AcceptedThresholdCandidate`."""

    date: date
    implied_value: float
    activity_id: str | None
    accepted: bool = False


@dataclass(frozen=True)
class ManualEntry:
    """An athlete- or coach-entered value, native units - always becomes the anchor on its own
    date regardless of whether it's higher or lower than the current value (unlike a measured
    candidate's upward-reset test), matching the existing `record_manual_value` rule.

    `already_recorded` is for an entry that already has its own ledger row (every manual entry a
    suffix resimulation's own date range happens to span, other than the one brand-new edit a
    manual-edit trigger is itself recording) - the day loop still applies its anchor-reset effect
    (so it keeps suppressing a later, weaker candidate exactly as it already does today - the 1.1
    regression), but does not append a `Step` for it, since resimulation never deletes an existing
    manual row and emitting one here would duplicate it."""

    date: date
    value: float
    activity_id: str | None = None
    already_recorded: bool = False


@dataclass(frozen=True)
class Step:
    """One ledger row `simulate` would write - native units, already rounded. `kind` is one of
    `MEASURED`/`MANUAL`/`DECAYED`."""

    value: float
    kind: str
    activity_id: str | None
    effective_from: date
    current_from: date


def _to_effort(field: str, value: float) -> float:
    return 1.0 / value if field == _PACE_FIELD else float(value)


def _from_effort(field: str, effort: float) -> float:
    return 1.0 / effort if field == _PACE_FIELD else effort


def _round_native(field: str, value: float) -> float:
    return float(round(value))


def _within_sanity_band(candidate_value: float, reference_value: float | None, sanity_pct: int) -> bool:
    """Same rule as `threshold_history._within_sanity_band` - always true with no reference yet."""
    if reference_value is None or reference_value == 0:
        return True
    return abs(candidate_value - reference_value) / reference_value <= sanity_pct / 100


class SanityCorroboration:
    """Issue #631: lets an upward sanity-band outlier through when other recent efforts agree with
    it, so a stale or junk-low sanity reference can't lock a threshold field forever.

    Without this, the band is checked against a reference that only moves when a candidate passes
    the band. A low first value (an easy 5 km spin seeding FTP at 58 W) then rejects every real
    effort more than sanity_pct above it, for the rest of the athlete's history. A single corrupt
    spike still fails, because nothing else agrees with it. Several efforts at a similar level
    are taken as evidence of a real change instead. The tracker can't tell independent efforts
    from one faulty sensor read repeatedly (an undetected duplicate, a stuck or miscalibrated
    meter), so a corroborated jump is never silent: candidate_statuses reports it as
    "corroborated", where it can be reviewed and excluded (ExcludedThresholdCandidate).

    Upward only: a run of low values is far more often dropouts or a missing power source than
    real detraining, and a real drop is what decay and manual entries are for.

    Feed it every activity with an implied value, in date order, rejected ones included. Call
    corroborates_upward before add, so an activity never corroborates itself. Java twin:
    SanityCorroboration."""

    MIN_AGREEING = 2  # how many *other* efforts must agree

    def __init__(self, window_days: int, sanity_pct: int):
        self.window_days = window_days
        self.sanity_pct = sanity_pct
        self._recent: deque[tuple[date, float]] = deque()

    def add(self, on: date, value: float) -> None:
        self._recent.append((on, value))

    def count(self, on: date, value: float) -> int:
        """How many efforts already added, dated within the trailing window ending `on`, lie
        within sanity_pct of `value`. The spread is measured relative to the lower of the two
        values, so agreement is symmetric and a high candidate can't widen its own band (at 30%,
        340 W and 260 W don't agree: 80 W is 31% of 260 W)."""
        cutoff = on - timedelta(days=self.window_days)
        while self._recent and self._recent[0][0] <= cutoff:
            self._recent.popleft()
        limit = self.sanity_pct / 100
        return sum(1 for _, other in self._recent if abs(other - value) / min(other, value) <= limit)

    def corroborates_upward(self, on: date, value: float, reference_value: float | None, lower_is_better: bool) -> bool:
        """Whether `value` is an upward outlier relative to `reference_value` that enough recent
        efforts agree with. False with no usable reference, since the band passes everything then."""
        if reference_value is None or reference_value == 0:
            return False
        upward = value < reference_value if lower_is_better else value > reference_value
        return upward and self.count(on, value) >= self.MIN_AGREEING


def _seeded_corroboration(
    settings: DecaySettings, candidates_by_day: dict[date, list[DecayCandidate]], before: date
) -> SanityCorroboration:
    """Issue #631: a tracker already fed every candidate dated before `before` - the lookback the
    callers gather but the day loop never visits - so an early in-loop outlier can be corroborated
    by them, as in threshold_history's own replays. Java twin: ThresholdDecay.seededCorroboration."""
    corroboration = SanityCorroboration(settings.window_days, settings.sanity_pct)
    for d in sorted(day for day in candidates_by_day if day < before):
        for candidate in candidates_by_day[d]:
            corroboration.add(d, candidate.implied_value)
    return corroboration


def decay_load_ratio(load_by_day: dict[date, float], anchor_date: date, as_of: date) -> float:
    """`as_of`'s above-Z2 load vs the load at the anchor's own measurement date, clamped to
    [0, 1] - 1.0 with no baseline load at the anchor (issue #485's open question 3). The same
    ratio `simulate`'s own day loop computes inline (which keeps its own copy rather than
    calling this); this public version is for the two once-per-call projection sites -
    threshold_history.upcoming_drop's and the summary's decay target. A day missing from
    `load_by_day` means zero load that day (the loop's own semantics), so pass a date with real
    load data - today, never a future one like the anchor's expiry: this can't detect a future
    `as_of`, and it would silently yield ratio 0.0, i.e. the worst-case floor."""
    load_today = load_by_day.get(as_of, 0.0)
    load_at_anchor = load_by_day.get(anchor_date, 0.0)
    return 1.0 if load_at_anchor < 1 else min(1.0, max(0.0, load_today / load_at_anchor))


def decay_target(
    field: str, anchor_value: float, successor_value: float | None, ratio: float, settings: DecaySettings
) -> float:
    """The value an anchor is currently easing towards, in native units (unrounded): the trailing
    window's successor - or, with no successor at all (a zero one counts as none: no real
    candidate can imply 0), the anchor less the load-adjusted amplitude, the same as the day loop.
    Issue #732: there's no floor under a successor any more. `ratio` is clamped to [0, 1], so an
    out-of-range value can't push the target above the anchor. Does the native<->effort
    conversion internally via `_to_effort`/`_from_effort`, so a `threshold_pace` target always
    comes out slower, never faster; callers only ever see native units."""
    if successor_value is not None and successor_value != 0:
        return _from_effort(field, _to_effort(field, successor_value))
    ratio = min(1.0, max(0.0, ratio))
    anchor_effort = _to_effort(field, anchor_value)
    amplitude = settings.min_pct + (settings.max_pct - settings.min_pct) * (1 - ratio)
    return _from_effort(field, anchor_effort * (1 - amplitude / 100.0))


def _daterange(start: date, end: date):
    d = start
    one_day = timedelta(days=1)
    while d <= end:
        yield d
        d += one_day


def _group_by_day(items, key=lambda item: item.date):
    by_day: dict[date, list] = defaultdict(list)
    for item in sorted(items, key=key):
        by_day[key(item)].append(item)
    return by_day


def simulate(
    field: str,
    settings: DecaySettings,
    seed_anchor_value: float | None,
    seed_anchor_date: date | None,
    seed_anchor_kind: str | None,
    candidates: list[DecayCandidate],
    manual_entries: list[ManualEntry],
    load_by_day: dict[date, float],
    start: date,
    end: date,
    seed_v_value: float | None = None,
    corrections: list[ManualEntry] | None = None,
    load_for_anchor: LoadForAnchor | None = None,
    emit_from: date | None = None,
) -> list[Step]:
    """The one entry point - see the module docstring for the effort-unit design and the
    `start`/seed contract. `seed_anchor_value`/`date`/`kind` describe the anchor already on file
    as of just before `start` (all `None` for a cold start with no prior anchor at all).
    `seed_v_value` is the ledger's current value as of `start - 1`, which can differ from
    `seed_anchor_value` once it's partway through decaying away from the anchor - omitted (or for
    a cold start), it defaults to `seed_anchor_value`, matching every pre-existing caller.

    `corrections` (issue #605) are correction-only manual rows - any date, including before
    `start` (the latest of those still matters, see `_simulate_enabled`). They only ever act as
    the sanity-band reference, never as an anchor or a value, so they never emit a `Step`. Only
    honoured in enabled mode: the disabled branch is never reached by a real caller (every one
    either only runs for a decay-enabled athlete or forces `enabled=True`).

    `load_for_anchor` (issue #732), if given, replaces `load_by_day`: the load is measured against
    an anchor, and the anchor can change mid-simulation (or not exist yet on a cold start), so the
    loop asks for each expired anchor's own series.

    `emit_from` (issue #732) resumes a ledger part-way through: the loop replays from `start` (the
    day after the seed anchor) to rebuild the exact value and successor window, but only days from
    `emit_from` on emit a `Step`. `seed_v_value` is then the ledger's value as of `emit_from - 1`.
    Earlier days are history the ledger already records, so nothing in them can move the anchor.
    Enabled mode only, like `corrections`."""
    candidates_by_day = _group_by_day(candidates)
    manual_by_day = {m.date: m for m in sorted(manual_entries, key=lambda m: m.date)}
    if settings.enabled:
        return _simulate_enabled(
            field,
            settings,
            seed_anchor_value,
            seed_anchor_date,
            candidates_by_day,
            manual_by_day,
            load_by_day,
            start,
            end,
            seed_v_value,
            sorted(corrections or [], key=lambda c: c.date),
            load_for_anchor,
            emit_from,
        )
    return _simulate_disabled(
        field,
        settings,
        seed_anchor_value,
        seed_anchor_date,
        seed_anchor_kind,
        candidates_by_day,
        manual_by_day,
        start,
        end,
    )


def _simulate_enabled(
    field: str,
    settings: DecaySettings,
    seed_anchor_value: float | None,
    seed_anchor_date: date | None,
    candidates_by_day: dict[date, list[DecayCandidate]],
    manual_by_day: dict[date, ManualEntry],
    load_by_day: dict[date, float],
    start: date,
    end: date,
    seed_v_value: float | None = None,
    corrections: list[ManualEntry] | None = None,
    load_for_anchor: LoadForAnchor | None = None,
    emit_from: date | None = None,
) -> list[Step]:
    """`corrections` must be sorted by date. The sanity-band reference is normally `v` itself,
    but a correction-only row overrides it from its own date until the next anchor reset (a
    manual entry or a measured upward reset) - the same "latest of the two" rule
    threshold_history._replay_full_history_into applies for a decay-disabled athlete (issue
    #605, following #494). A correction never touches `v`, the anchor, or the successor window,
    so it can let a later ride qualify but can never itself become the value."""
    corrections = corrections or []
    # Seed the override from the latest correction before `start`, unless the seed anchor is at
    # least as recent (ties go to the correction, same as the decay-off replay's own rule).
    sanity_override: float | None = None
    next_correction_idx = 0
    while next_correction_idx < len(corrections) and corrections[next_correction_idx].date < start:
        prior = corrections[next_correction_idx]
        next_correction_idx += 1
        if seed_anchor_date is None or prior.date >= seed_anchor_date:
            sanity_override = _round_native(field, prior.value)
        else:
            sanity_override = None

    a = seed_anchor_date
    anchor_effort = _to_effort(field, seed_anchor_value) if seed_anchor_value is not None else None
    effective_seed_v = seed_v_value if seed_v_value is not None else seed_anchor_value
    v_effort = _to_effort(field, effective_seed_v) if effective_seed_v is not None else None
    ledger_effort = v_effort
    emit_from = max(emit_from or start, start)
    if emit_from > start:
        v_effort = anchor_effort  # replayed from the anchor; the ledger's value is reconciled at emit_from
    # The successor pool: qualifying *activities* only (not manual entries - see 2.1 of the plan
    # doc), sliding-window-maximum pruned exactly like threshold_history.py's own window scan.
    window: list[tuple[date, float, str | None]] = []
    last_emitted_native = (
        _round_native(field, _from_effort(field, ledger_effort)) if ledger_effort is not None else None
    )
    steps: list[Step] = []
    load_anchor: tuple[float, date] | None = None  # the anchor load_by_day was last fetched for

    corroboration = _seeded_corroboration(settings, candidates_by_day, start)
    for d in _daterange(start, end):
        if d == emit_from and d > start and v_effort is not None and ledger_effort is not None:
            # A ledger written under different inputs can sit below the replayed value. A decayed
            # value never rises, so carry on from the ledger's. When the two agree this is a no-op.
            if _to_effort(field, _round_native(field, _from_effort(field, v_effort))) > ledger_effort:
                v_effort = ledger_effort

        anchor_event: tuple[str, str | None, date] | None = None
        # Set when an already-recorded manual entry resets the anchor this day - its own ledger
        # row already exists, so the dedup fallback below must not mistake the resulting value
        # change for a fresh decay step; it just needs last_emitted_native brought up to date.
        suppress_emission = False

        manual = manual_by_day.get(d)
        if manual is not None:
            anchor_effort = _to_effort(field, manual.value)
            a = d
            v_effort = anchor_effort
            sanity_override = None
            if manual.already_recorded:
                suppress_emission = True
            else:
                anchor_event = (MANUAL, manual.activity_id, d)

        # After the manual reset above, so a same-day correction still wins over it.
        while next_correction_idx < len(corrections) and corrections[next_correction_idx].date <= d:
            sanity_override = _round_native(field, corrections[next_correction_idx].value)
            next_correction_idx += 1

        if sanity_override is not None:
            ref_native = sanity_override
        else:
            ref_native = _round_native(field, _from_effort(field, v_effort)) if v_effort is not None else None
        for candidate in candidates_by_day.get(d, []):
            # Issue #631: recorded before the verdict, rejected or not, so it can corroborate later ones.
            corroborated = corroboration.corroborates_upward(
                d, candidate.implied_value, ref_native, field == _PACE_FIELD
            )
            corroboration.add(d, candidate.implied_value)
            if (
                not candidate.accepted
                and ref_native is not None
                and not _within_sanity_band(candidate.implied_value, ref_native, settings.sanity_pct)
                and not corroborated
            ):
                continue
            candidate_effort = _to_effort(field, candidate.implied_value)
            is_upward_reset = v_effort is None or candidate_effort >= _to_effort(
                field, _round_native(field, _from_effort(field, v_effort))
            )
            if is_upward_reset and d < emit_from:
                continue  # the ledger, already written for this day, didn't take it as an anchor
            window = [w for w in window if w[1] >= candidate_effort]
            window.append((d, candidate_effort, candidate.activity_id))
            if is_upward_reset:
                anchor_effort = candidate_effort
                a = d
                v_effort = candidate_effort
                anchor_event = (MEASURED, candidate.activity_id, d)
                sanity_override = None
                ref_native = _round_native(field, _from_effort(field, v_effort))

        cutoff = d - timedelta(days=settings.window_days)
        window = [w for w in window if w[0] > cutoff]

        if v_effort is not None:
            expiry = a + timedelta(days=settings.window_days + 1)
            if d < expiry:
                v_effort = anchor_effort
            else:
                # Issue #732: ease towards the best effort still in the window, with no floor under
                # it - a recent measurement governs once the anchor has expired. Only with no
                # recent effort at all does the load decide how far the anchor decays.
                successor_effort = max((w[1] for w in window), default=None)
                if successor_effort is not None:
                    target_effort = successor_effort
                else:
                    if load_for_anchor is not None:
                        anchor_key = (_round_native(field, _from_effort(field, anchor_effort)), a)
                        if anchor_key != load_anchor:
                            load_by_day, load_anchor = load_for_anchor(*anchor_key), anchor_key
                    load_today = load_by_day.get(d, 0.0)
                    load_at_anchor = load_by_day.get(a, 0.0)
                    ratio = 1.0 if load_at_anchor < 1 else min(1.0, max(0.0, load_today / load_at_anchor))
                    amplitude = settings.min_pct + (settings.max_pct - settings.min_pct) * (1 - ratio)
                    target_effort = anchor_effort * (1 - amplitude / 100.0)
                decay_factor = math.exp(-1.0 / settings.tau_days)
                v_effort = min(v_effort, target_effort + (v_effort - target_effort) * decay_factor)

        if v_effort is not None and d >= emit_from:
            new_native = _round_native(field, _from_effort(field, v_effort))
            if anchor_event is not None:
                kind, activity_id, effective_from = anchor_event
                steps.append(Step(new_native, kind, activity_id, effective_from, d))
                last_emitted_native = new_native
            elif suppress_emission:
                last_emitted_native = new_native
            elif last_emitted_native is None or new_native != last_emitted_native:
                steps.append(Step(new_native, DECAYED, None, d, d))
                last_emitted_native = new_native

    return steps


def _simulate_disabled(
    field: str,
    settings: DecaySettings,
    seed_anchor_value: float | None,
    seed_anchor_date: date | None,
    seed_anchor_kind: str | None,
    candidates_by_day: dict[date, list[DecayCandidate]],
    manual_by_day: dict[date, ManualEntry],
    start: date,
    end: date,
) -> list[Step]:
    """Decay off: reproduces today's behaviour (`threshold_history._replay_full_history_into`'s
    sliding-window maximum, generalized to effort units) - whichever qualifying activity or manual
    entry is the current window's best takes over the instant the old one ages out or is beaten,
    with no decay curve in between. Unlike enabled mode, manual entries compete in the same window
    as activities rather than unconditionally overriding it - there's no decay clock here for an
    unconditional override to usefully "reset"."""
    # (date, effort, kind, activity_id, already_recorded) - the last flag mirrors ManualEntry's
    # own: skip emitting a Step for this window member even if it becomes the window max, since
    # it already has its own ledger row (a seed anchor is, by construction, always one of these).
    window: list[tuple[date, float, str, str | None, bool]] = []
    if seed_anchor_value is not None:
        window.append((seed_anchor_date, _to_effort(field, seed_anchor_value), seed_anchor_kind, None, True))
    last_emitted_native = _round_native(field, _from_effort(field, window[0][1])) if window else None
    steps: list[Step] = []

    loop_start = min(start, seed_anchor_date) if seed_anchor_date is not None else start
    corroboration = _seeded_corroboration(settings, candidates_by_day, loop_start)
    for d in _daterange(loop_start, end):
        manual = manual_by_day.get(d)
        if manual is not None:
            manual_effort = _to_effort(field, manual.value)
            window = [w for w in window if w[1] >= manual_effort]
            window.append((d, manual_effort, MANUAL, manual.activity_id, manual.already_recorded))

        ref_effort = window[0][1] if window else None
        ref_native = _round_native(field, _from_effort(field, ref_effort)) if ref_effort is not None else None
        for candidate in candidates_by_day.get(d, []):
            # Issue #631: recorded before the verdict, rejected or not, so it can corroborate later ones.
            corroborated = corroboration.corroborates_upward(
                d, candidate.implied_value, ref_native, field == _PACE_FIELD
            )
            corroboration.add(d, candidate.implied_value)
            if (
                not candidate.accepted
                and ref_native is not None
                and not _within_sanity_band(candidate.implied_value, ref_native, settings.sanity_pct)
                and not corroborated
            ):
                continue
            candidate_effort = _to_effort(field, candidate.implied_value)
            window = [w for w in window if w[1] >= candidate_effort]
            window.append((d, candidate_effort, MEASURED, candidate.activity_id, False))
            ref_native = _round_native(field, _from_effort(field, window[0][1]))

        cutoff = d - timedelta(days=settings.window_days)
        window = [w for w in window if w[0] > cutoff]

        if d >= start:
            if window:
                best_date, best_effort, best_kind, best_activity_id, best_already_recorded = window[0]
                new_native = _round_native(field, _from_effort(field, best_effort))
                if not best_already_recorded and (last_emitted_native is None or new_native != last_emitted_native):
                    steps.append(Step(new_native, best_kind, best_activity_id, best_date, d))
                last_emitted_native = new_native
            else:
                last_emitted_native = None

    return steps
