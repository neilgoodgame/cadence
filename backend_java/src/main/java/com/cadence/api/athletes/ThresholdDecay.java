package com.cadence.api.athletes;

import java.time.LocalDate;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.stream.Collectors;

/**
 * Pure day-by-day threshold decay simulation (issue #485, slice 1 of the threshold-decay plan at
 * docs/plans/threshold-decay.md). Gives a threshold value a gradual decay curve once its
 * anchoring evidence ages out of the trailing window, instead of the cliff
 * {@link ThresholdHistoryCalculator#currentWindowValue}/{@link ThresholdHistoryCalculator#replayFullHistory}
 * produce today when a better-but-now-stale candidate simply falls out of the window and the
 * next-best one (however much lower) takes over immediately.
 *
 * <p>Pure/read-only, no JPA - unit-testable with no database, static and final like {@link
 * com.cadence.api.activities.calc.TssCalculator}. Everything here operates on plain inputs the
 * caller already has; wiring this into ingest/manual-edit/refresh/rebuild, the intensity
 * histogram that would produce {@code loadByDay} for real, and the daily cron job that would call
 * this for every athlete are all deferred to a follow-up slice.
 *
 * <p>All arithmetic happens in <b>effort units</b> ({@code e = 1/value} for {@code
 * THRESHOLD_PACE}, since a lower pace is the improvement there; {@code e = value} for every other
 * field, where higher is the improvement) rather than native units, so the single recurrence below
 * doesn't need a field-specific branch: "higher effort is always better" holds uniformly, including
 * for the {@code x >= round(v)} upward-reset test and the {@code min(v, ...)} "never eases upward"
 * clamp. Native units (watts, or whole seconds/km for pace) are only ever used at the boundary -
 * inputs and {@link Step#value()}.
 *
 * <p><b>The start/seed contract</b>: {@code start} must be no later than {@code seedAnchorDate +
 * settings.windowDays() + 1} (the anchor's own expiry) - i.e. {@code v} has not yet started
 * decaying away from the seed anchor's value by the time {@code start} is reached. In practice
 * every caller passes {@code start == seedAnchorDate} (resuming right at the anchor that's
 * already on file) or an earlier date (a cold start with no prior anchor, {@code
 * seedAnchorValue == null}). {@code candidates}/{@code manualEntries} must NOT include whatever
 * activity/edit already produced the seed anchor itself - only genuinely new evidence the caller
 * hasn't already folded into the seed. They should, however, include anything from up to {@code
 * settings.windowDays()} before {@code start} that's still within the trailing window, so the day
 * loop's own sliding-window successor tracking (see {@link DecayCandidate}) starts correctly
 * populated rather than empty.
 */
public final class ThresholdDecay {

	public static final String MEASURED = "measured";
	public static final String MANUAL = "manual";
	public static final String DECAYED = "decayed";

	public record DecaySettings(
			int windowDays, int sanityPct, double tauDays, double minPct, double maxPct, boolean enabled) {
	}

	/** A qualifying activity's implied value for {@code field} on {@code date} - native units,
	 * already rounded (as {@code ThresholdHistoryCalculator}'s own impliedValueDetail already
	 * does). {@code accepted} bypasses the sanity band, mirroring {@code
	 * AcceptedThresholdCandidate}. */
	public record DecayCandidate(LocalDate date, double impliedValue, String activityId, boolean accepted) {
		public DecayCandidate(LocalDate date, double impliedValue, String activityId) {
			this(date, impliedValue, activityId, false);
		}
	}

	/** An athlete- or coach-entered value, native units - always becomes the anchor on its own
	 * date regardless of whether it's higher or lower than the current value (unlike a measured
	 * candidate's upward-reset test), matching the existing recordManualValue rule.
	 *
	 * <p>{@code alreadyRecorded} is for an entry that already has its own ledger row (every
	 * manual entry a suffix resimulation's own date range happens to span, other than the one
	 * brand-new edit a manual-edit trigger is itself recording) - the day loop still applies its
	 * anchor-reset effect (so it keeps suppressing a later, weaker candidate exactly as it
	 * already does today - the 1.1 regression), but does not append a {@link Step} for it, since
	 * resimulation never deletes an existing manual row and emitting one here would duplicate
	 * it. */
	public record ManualEntry(LocalDate date, double value, String activityId, boolean alreadyRecorded) {
		public ManualEntry(LocalDate date, double value) {
			this(date, value, null, false);
		}

		public ManualEntry(LocalDate date, double value, String activityId) {
			this(date, value, activityId, false);
		}
	}

	/** One ledger row {@link #simulate} would write - native units, already rounded. {@code kind}
	 * is one of {@link #MEASURED}/{@link #MANUAL}/{@link #DECAYED}. */
	public record Step(double value, String kind, String activityId, LocalDate effectiveFrom, LocalDate currentFrom) {
	}

	// Pace is seconds/km - a lower value is the improvement, the opposite of every other field
	// (same distinction ThresholdHistoryCalculator's own LOWER_IS_BETTER draws) - but here it only
	// ever matters for the effort-unit conversion, not as a separate comparison branch (see class
	// Javadoc).
	private static final ThresholdField PACE_FIELD = ThresholdField.THRESHOLD_PACE;

	private static double toEffort(ThresholdField field, double value) {
		return field == PACE_FIELD ? 1.0 / value : value;
	}

	private static double fromEffort(ThresholdField field, double effort) {
		return field == PACE_FIELD ? 1.0 / effort : effort;
	}

	private static double roundNative(double value) {
		return Math.round(value);
	}

	/** Same rule as {@code ThresholdHistoryCalculator.withinSanityBand} - always true with no
	 * reference yet. */
	private static boolean withinSanityBand(double candidateValue, Double referenceValue, int sanityPct) {
		if (referenceValue == null || referenceValue == 0) {
			return true;
		}
		double deviation = Math.abs(candidateValue - referenceValue) / referenceValue;
		return deviation <= sanityPct / 100.0;
	}

	/** Issue #631: a corroboration tracker already fed every candidate dated before {@code
	 * before} - the lookback the callers gather (windowDays before the replay start) but the day
	 * loop itself never visits - so an early in-loop outlier can be corroborated by them, as in
	 * {@code ThresholdHistoryCalculator}'s own replays. */
	private static SanityCorroboration seededCorroboration(
			DecaySettings settings, Map<LocalDate, List<DecayCandidate>> candidatesByDay, LocalDate before) {
		SanityCorroboration corroboration = new SanityCorroboration(settings.windowDays(), settings.sanityPct());
		candidatesByDay.keySet().stream().filter(d -> d.isBefore(before)).sorted().forEach(d -> {
			for (DecayCandidate candidate : candidatesByDay.get(d)) {
				corroboration.add(d, candidate.impliedValue());
			}
		});
		return corroboration;
	}

	/** {@code asOf}'s above-Z2 load vs the load at the anchor's own measurement date, clamped to
	 * [0, 1] - 1.0 with no baseline load at the anchor (issue #485's open question 3). The same
	 * ratio {@link #simulateEnabled}'s own day loop computes inline (which keeps its own copy
	 * rather than calling this); this public version is for the two once-per-call projection
	 * sites - {@link ThresholdHistoryCalculator#upcomingDrop}'s and the summary's decay target.
	 * A day missing from {@code loadByDay} means zero load that day (the loop's own semantics),
	 * so pass a date with real load data - today, never a future one like the anchor's expiry:
	 * this can't detect a future {@code asOf}, and it would silently yield ratio 0.0, i.e. the
	 * worst-case floor. */
	public static double decayLoadRatio(Map<LocalDate, Double> loadByDay, LocalDate anchorDate, LocalDate asOf) {
		double loadToday = loadByDay.getOrDefault(asOf, 0.0);
		double loadAtAnchor = loadByDay.getOrDefault(anchorDate, 0.0);
		return loadAtAnchor < 1 ? 1.0 : Math.min(1.0, Math.max(0.0, loadToday / loadAtAnchor));
	}

	/** The value an anchor is currently easing towards, in native units (unrounded): the trailing
	 * window's successor - or, with no successor at all (a zero one counts as none: no real
	 * candidate can imply 0), the anchor less the load-adjusted amplitude, the same as the day
	 * loop. Issue #732: there's no floor under a successor any more. {@code ratio} is clamped to
	 * [0, 1], so an out-of-range value can't push the target above the anchor. Does the
	 * native<->effort conversion internally via {@link #toEffort}/{@link #fromEffort}, so a
	 * {@code THRESHOLD_PACE} target always comes out slower, never faster; callers only ever see
	 * native units. */
	public static double decayTarget(
			ThresholdField field, double anchorValue, Double successorValue, double ratio, DecaySettings settings) {
		if (successorValue != null && successorValue != 0) {
			return fromEffort(field, toEffort(field, successorValue));
		}
		ratio = Math.min(1.0, Math.max(0.0, ratio));
		double anchorEffort = toEffort(field, anchorValue);
		double amplitude = settings.minPct() + (settings.maxPct() - settings.minPct()) * (1 - ratio);
		return fromEffort(field, anchorEffort * (1 - amplitude / 100.0));
	}

	private static Map<LocalDate, List<DecayCandidate>> groupByDay(List<DecayCandidate> candidates) {
		Map<LocalDate, List<DecayCandidate>> byDay = new TreeMap<>();
		for (DecayCandidate c : candidates) {
			byDay.computeIfAbsent(c.date(), k -> new ArrayList<>()).add(c);
		}
		return byDay;
	}

	private static Map<LocalDate, ManualEntry> indexByDay(List<ManualEntry> entries) {
		Map<LocalDate, ManualEntry> byDay = new HashMap<>();
		for (ManualEntry m : entries) {
			byDay.put(m.date(), m);
		}
		return byDay;
	}

	/** The one entry point - see the class Javadoc for the effort-unit design and the start/seed
	 * contract. {@code seedAnchorValue}/{@code seedAnchorDate}/{@code seedAnchorKind} describe the
	 * anchor already on file as of just before {@code start} (all null for a cold start with no
	 * prior anchor at all). */
	public static List<Step> simulate(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			String seedAnchorKind, List<DecayCandidate> candidates, List<ManualEntry> manualEntries,
			Map<LocalDate, Double> loadByDay, LocalDate start, LocalDate end) {
		return simulate(field, settings, seedAnchorValue, seedAnchorDate, seedAnchorKind, candidates, manualEntries,
				loadByDay, start, end, null);
	}

	/** As the ten-argument overload, but {@code seedVValue} is the ledger's current value as of
	 * {@code start} minus one day, which can differ from {@code seedAnchorValue} once it's
	 * partway through decaying away from the anchor - null defaults it to {@code
	 * seedAnchorValue}, matching every pre-existing caller. */
	public static List<Step> simulate(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			String seedAnchorKind, List<DecayCandidate> candidates, List<ManualEntry> manualEntries,
			Map<LocalDate, Double> loadByDay, LocalDate start, LocalDate end, Double seedVValue) {
		return simulate(field, settings, seedAnchorValue, seedAnchorDate, seedAnchorKind, candidates, manualEntries,
				loadByDay, start, end, seedVValue, List.of());
	}

	/** As the eleven-argument overload, plus {@code corrections} (issue #605): correction-only
	 * manual rows, any date - including before {@code start}, since the latest of those can still
	 * be the live reference (see {@link #simulateEnabled}). They only ever act as the sanity-band
	 * reference, never as an anchor or a value, so they never emit a {@link Step}. Only honoured
	 * in enabled mode: the disabled branch is never reached by a real caller (every one either
	 * only runs for a decay-enabled athlete or forces enabled=true). */
	public static List<Step> simulate(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			String seedAnchorKind, List<DecayCandidate> candidates, List<ManualEntry> manualEntries,
			Map<LocalDate, Double> loadByDay, LocalDate start, LocalDate end, Double seedVValue,
			List<ManualEntry> corrections) {
		Map<LocalDate, List<DecayCandidate>> candidatesByDay = groupByDay(candidates);
		Map<LocalDate, ManualEntry> manualByDay = indexByDay(manualEntries);
		if (settings.enabled()) {
			List<ManualEntry> sortedCorrections = new ArrayList<>(corrections != null ? corrections : List.of());
			sortedCorrections.sort(Comparator.comparing(ManualEntry::date));
			return simulateEnabled(field, settings, seedAnchorValue, seedAnchorDate, candidatesByDay, manualByDay,
					(anchorValue, anchorDate) -> loadByDay, start, start, end, seedVValue, sortedCorrections);
		}
		return simulateDisabled(
				field, settings, seedAnchorValue, seedAnchorDate, seedAnchorKind, candidatesByDay, manualByDay, start, end);
	}

	private record WindowEntry(LocalDate date, double effort, String activityId) {
	}

	/** {@code corrections} must be sorted by date. The sanity-band reference is normally {@code
	 * v} itself, but a correction-only row overrides it from its own date until the next anchor
	 * reset (a manual entry or a measured upward reset) - the same "latest of the two" rule
	 * {@link ThresholdHistoryCalculator}'s replayFullHistory applies for a decay-disabled athlete
	 * (issue #605, following #494). A correction never touches {@code v}, the anchor, or the
	 * successor window, so it can let a later ride qualify but can never itself become the
	 * value. */
	/** The load series measured against one anchor (its value in native units, and its date). */
	@FunctionalInterface
	public interface LoadForAnchor {
		Map<LocalDate, Double> loadByDay(double anchorValue, LocalDate anchorDate);
	}

	/** Issue #732: resumes a ledger part-way through (enabled mode only). The loop replays from
	 * {@code start} (the day after the seed anchor) to rebuild the exact value and successor
	 * window, but only days from {@code emitFrom} on emit a {@link Step}. {@code seedVValue} is
	 * then the ledger's value as of {@code emitFrom} minus one day. Earlier days are history the
	 * ledger already records, so nothing in them can move the anchor.
	 *
	 * <p>{@code loadForAnchor} replaces the fixed load map: the load is measured against an
	 * anchor, and the anchor can change mid-simulation (or not exist yet on a cold start), so the
	 * loop asks for each expired anchor's own series. */
	public static List<Step> resume(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			List<DecayCandidate> candidates, List<ManualEntry> manualEntries, LoadForAnchor loadForAnchor,
			LocalDate start, LocalDate emitFrom, LocalDate end, Double seedVValue, List<ManualEntry> corrections) {
		List<ManualEntry> sortedCorrections = new ArrayList<>(corrections);
		sortedCorrections.sort(Comparator.comparing(ManualEntry::date));
		return simulateEnabled(field, settings, seedAnchorValue, seedAnchorDate, groupByDay(candidates),
				indexByDay(manualEntries), loadForAnchor, start, emitFrom, end, seedVValue, sortedCorrections);
	}

	private static List<Step> simulateEnabled(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			Map<LocalDate, List<DecayCandidate>> candidatesByDay, Map<LocalDate, ManualEntry> manualByDay,
			LoadForAnchor loadForAnchor, LocalDate start, LocalDate requestedEmitFrom, LocalDate end, Double seedVValue,
			List<ManualEntry> corrections) {
		LocalDate emitFrom = requestedEmitFrom.isAfter(start) ? requestedEmitFrom : start;
		// Seed the override from the latest correction before start, unless the seed anchor is at
		// least as recent (ties go to the correction, same as the decay-off replay's own rule).
		Double sanityOverride = null;
		int nextCorrectionIdx = 0;
		while (nextCorrectionIdx < corrections.size() && corrections.get(nextCorrectionIdx).date().isBefore(start)) {
			ManualEntry prior = corrections.get(nextCorrectionIdx++);
			sanityOverride = seedAnchorDate == null || !prior.date().isBefore(seedAnchorDate)
					? roundNative(prior.value())
					: null;
		}

		LocalDate a = seedAnchorDate;
		Double anchorEffort = seedAnchorValue != null ? toEffort(field, seedAnchorValue) : null;
		Double effectiveSeedV = seedVValue != null ? seedVValue : seedAnchorValue;
		Double ledgerEffort = effectiveSeedV != null ? toEffort(field, effectiveSeedV) : null;
		// A resumed run is replayed from the anchor; the ledger's value is reconciled at emitFrom.
		Double vEffort = emitFrom.isAfter(start) ? anchorEffort : ledgerEffort;
		// The successor pool: qualifying *activities* only (not manual entries - see 2.1 of the
		// plan doc), sliding-window-maximum pruned exactly like ThresholdHistoryCalculator's own
		// window scan.
		List<WindowEntry> window = new ArrayList<>();
		Double lastEmittedNative = ledgerEffort != null ? roundNative(fromEffort(field, ledgerEffort)) : null;
		// The current anchor's load series, fetched only once that anchor has expired.
		Map<LocalDate, Double> loadByDay = null;
		Double loadAnchorValue = null;
		LocalDate loadAnchorDate = null;
		List<Step> steps = new ArrayList<>();

		SanityCorroboration corroboration = seededCorroboration(settings, candidatesByDay, start);
		for (LocalDate d = start; !d.isAfter(end); d = d.plusDays(1)) {
			// A ledger written under different inputs can sit below the replayed value. A decayed
			// value never rises, so carry on from the ledger's. When the two agree this is a no-op.
			if (d.equals(emitFrom) && d.isAfter(start) && vEffort != null && ledgerEffort != null
					&& toEffort(field, roundNative(fromEffort(field, vEffort))) > ledgerEffort) {
				vEffort = ledgerEffort;
			}

			String eventKind = null;
			String eventActivityId = null;
			LocalDate eventEffectiveFrom = null;
			// Set when an already-recorded manual entry resets the anchor this day - its own
			// ledger row already exists, so the dedup fallback below must not mistake the
			// resulting value change for a fresh decay step; it just needs lastEmittedNative
			// brought up to date.
			boolean suppressEmission = false;

			ManualEntry manual = manualByDay.get(d);
			if (manual != null) {
				anchorEffort = toEffort(field, manual.value());
				a = d;
				vEffort = anchorEffort;
				sanityOverride = null;
				if (manual.alreadyRecorded()) {
					suppressEmission = true;
				}
				else {
					eventKind = MANUAL;
					eventActivityId = manual.activityId();
					eventEffectiveFrom = d;
				}
			}

			// After the manual reset above, so a same-day correction still wins over it.
			while (nextCorrectionIdx < corrections.size() && !corrections.get(nextCorrectionIdx).date().isAfter(d)) {
				sanityOverride = roundNative(corrections.get(nextCorrectionIdx++).value());
			}

			Double refNative = sanityOverride != null ? sanityOverride
					: vEffort != null ? Double.valueOf(roundNative(fromEffort(field, vEffort))) : null;
			for (DecayCandidate candidate : candidatesByDay.getOrDefault(d, List.of())) {
				// Issue #631: recorded before the verdict, rejected or not, so it can corroborate later ones.
				boolean corroborated = corroboration.corroboratesUpward(
						d, candidate.impliedValue(), refNative, field == PACE_FIELD);
				corroboration.add(d, candidate.impliedValue());
				if (!candidate.accepted() && refNative != null
						&& !withinSanityBand(candidate.impliedValue(), refNative, settings.sanityPct()) && !corroborated) {
					continue;
				}
				double candidateEffort = toEffort(field, candidate.impliedValue());
				boolean isUpwardReset = vEffort == null || candidateEffort >= toEffort(field, roundNative(fromEffort(field, vEffort)));
				if (isUpwardReset && d.isBefore(emitFrom)) {
					continue; // the ledger, already written for this day, didn't take it as an anchor
				}
				window = window.stream().filter(w -> w.effort() >= candidateEffort).collect(Collectors.toCollection(ArrayList::new));
				window.add(new WindowEntry(d, candidateEffort, candidate.activityId()));
				if (isUpwardReset) {
					anchorEffort = candidateEffort;
					a = d;
					vEffort = candidateEffort;
					eventKind = MEASURED;
					eventActivityId = candidate.activityId();
					eventEffectiveFrom = d;
					sanityOverride = null;
					refNative = roundNative(fromEffort(field, vEffort));
				}
			}

			LocalDate cutoff = d.minusDays(settings.windowDays());
			window = window.stream().filter(w -> w.date().isAfter(cutoff)).collect(Collectors.toCollection(ArrayList::new));

			if (vEffort != null) {
				LocalDate expiry = a.plusDays(settings.windowDays() + 1L);
				if (d.isBefore(expiry)) {
					vEffort = anchorEffort;
				}
				else {
					// Issue #732: ease towards the best effort still in the window, with no floor
					// under it - a recent measurement governs once the anchor has expired. Only with
					// no recent effort at all does the load decide how far the anchor decays.
					Double successorEffort = window.stream().map(WindowEntry::effort).max(Comparator.naturalOrder()).orElse(null);
					double targetEffort;
					if (successorEffort != null) {
						targetEffort = successorEffort;
					}
					else {
						double anchorValue = roundNative(fromEffort(field, anchorEffort));
						if (loadByDay == null || anchorValue != loadAnchorValue || !a.equals(loadAnchorDate)) {
							loadByDay = loadForAnchor.loadByDay(anchorValue, a);
							loadAnchorValue = anchorValue;
							loadAnchorDate = a;
						}
						double loadToday = loadByDay.getOrDefault(d, 0.0);
						double loadAtAnchor = loadByDay.getOrDefault(a, 0.0);
						double ratio = loadAtAnchor < 1 ? 1.0 : Math.min(1.0, Math.max(0.0, loadToday / loadAtAnchor));
						double amplitude = settings.minPct() + (settings.maxPct() - settings.minPct()) * (1 - ratio);
						targetEffort = anchorEffort * (1 - amplitude / 100.0);
					}
					double decayFactor = Math.exp(-1.0 / settings.tauDays());
					vEffort = Math.min(vEffort, targetEffort + (vEffort - targetEffort) * decayFactor);
				}
			}

			if (vEffort != null && !d.isBefore(emitFrom)) {
				double newNative = roundNative(fromEffort(field, vEffort));
				if (eventKind != null) {
					steps.add(new Step(newNative, eventKind, eventActivityId, eventEffectiveFrom, d));
					lastEmittedNative = newNative;
				}
				else if (suppressEmission) {
					lastEmittedNative = newNative;
				}
				else if (lastEmittedNative == null || newNative != lastEmittedNative) {
					steps.add(new Step(newNative, DECAYED, null, d, d));
					lastEmittedNative = newNative;
				}
			}
		}

		return steps;
	}

	// The trailing alreadyRecorded flag mirrors ManualEntry's own: skip emitting a Step for this
	// window member even if it becomes the window max, since it already has its own ledger row
	// (a seed anchor is, by construction, always one of these).
	private record LegacyWindowEntry(LocalDate date, double effort, String kind, String activityId, boolean alreadyRecorded) {
	}

	/** Decay off: reproduces today's behaviour ({@code
	 * ThresholdHistoryCalculator.replayFullHistory}'s sliding-window maximum, generalized to
	 * effort units) - whichever qualifying activity or manual entry is the current window's best
	 * takes over the instant the old one ages out or is beaten, with no decay curve in between.
	 * Unlike enabled mode, manual entries compete in the same window as activities rather than
	 * unconditionally overriding it - there's no decay clock here for an unconditional override to
	 * usefully "reset". */
	private static List<Step> simulateDisabled(
			ThresholdField field, DecaySettings settings, Double seedAnchorValue, LocalDate seedAnchorDate,
			String seedAnchorKind, Map<LocalDate, List<DecayCandidate>> candidatesByDay,
			Map<LocalDate, ManualEntry> manualByDay, LocalDate start, LocalDate end) {
		List<LegacyWindowEntry> window = new ArrayList<>();
		if (seedAnchorValue != null) {
			window.add(new LegacyWindowEntry(seedAnchorDate, toEffort(field, seedAnchorValue), seedAnchorKind, null, true));
		}
		Double lastEmittedNative = window.isEmpty() ? null : roundNative(fromEffort(field, window.get(0).effort()));
		List<Step> steps = new ArrayList<>();

		LocalDate loopStart = seedAnchorDate != null && seedAnchorDate.isBefore(start) ? seedAnchorDate : start;
		SanityCorroboration corroboration = seededCorroboration(settings, candidatesByDay, loopStart);
		for (LocalDate d = loopStart; !d.isAfter(end); d = d.plusDays(1)) {
			ManualEntry manual = manualByDay.get(d);
			if (manual != null) {
				double manualEffort = toEffort(field, manual.value());
				window = window.stream().filter(w -> w.effort() >= manualEffort).collect(Collectors.toCollection(ArrayList::new));
				window.add(new LegacyWindowEntry(d, manualEffort, MANUAL, manual.activityId(), manual.alreadyRecorded()));
			}

			Double refNative = window.isEmpty() ? null : roundNative(fromEffort(field, window.get(0).effort()));
			for (DecayCandidate candidate : candidatesByDay.getOrDefault(d, List.of())) {
				// Issue #631: recorded before the verdict, rejected or not, so it can corroborate later ones.
				boolean corroborated = corroboration.corroboratesUpward(
						d, candidate.impliedValue(), refNative, field == PACE_FIELD);
				corroboration.add(d, candidate.impliedValue());
				if (!candidate.accepted() && refNative != null
						&& !withinSanityBand(candidate.impliedValue(), refNative, settings.sanityPct()) && !corroborated) {
					continue;
				}
				double candidateEffort = toEffort(field, candidate.impliedValue());
				window = window.stream().filter(w -> w.effort() >= candidateEffort).collect(Collectors.toCollection(ArrayList::new));
				window.add(new LegacyWindowEntry(d, candidateEffort, MEASURED, candidate.activityId(), false));
				refNative = roundNative(fromEffort(field, window.get(0).effort()));
			}

			LocalDate cutoff = d.minusDays(settings.windowDays());
			window = window.stream().filter(w -> w.date().isAfter(cutoff)).collect(Collectors.toCollection(ArrayList::new));

			if (!d.isBefore(start)) {
				if (!window.isEmpty()) {
					LegacyWindowEntry best = window.get(0);
					double newNative = roundNative(fromEffort(field, best.effort()));
					if (!best.alreadyRecorded() && (lastEmittedNative == null || newNative != lastEmittedNative)) {
						steps.add(new Step(newNative, best.kind(), best.activityId(), best.date(), d));
					}
					lastEmittedNative = newNative;
				}
				else {
					lastEmittedNative = null;
				}
			}
		}

		return steps;
	}

	private ThresholdDecay() {
	}
}
