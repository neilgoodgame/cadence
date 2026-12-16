package com.cadence.api.activities;

import java.time.Duration;
import java.time.Instant;

/** ts window for pruning a record lookup to the partitions an activity's stream can touch
 * (issue #698). {@code record} is RANGE-partitioned on {@code ts}, and a predicate on
 * {@code activity_id} alone can't prune - it fans out across all ~126 monthly partitions, and
 * on staging that per-partition planning/probing was the measured cost of the editor's Undo and
 * Apply (see RecordRepository's own warnings and the #698 captures). A window derived from the
 * activity's own timing prunes the plan to the one or two partitions its seconds can live in.
 *
 * <p>The window is deliberately generous: paused streams carry {@code ts} seconds beyond
 * {@code start_date + moving_time} by the paused wall time, historical activities have a null
 * {@code elapsed_seconds}, and imported streams can carry clock skew - a window too tight by a
 * few hours would silently drop seconds that callers must restore. Callers therefore still
 * re-check the bounded lookup against their requested-second count and fall back to the
 * unbounded query when it comes back short, so this class only ever decides what is fast,
 * never what is correct.
 *
 * <p>Returns null when no trustworthy window exists (missing start date, non-positive or
 * implausibly long duration): the caller runs unbounded instead of guessing. */
record RecordLookupWindow(Instant startInclusive, Instant endExclusive) {

	private static final Duration SKEW_MARGIN = Duration.ofHours(1);

	/** Longest stream this could ever plausibly describe; beyond that the activity's timing is
	 * corrupt and a derived window is a guess, so no window is derived at all. */
	private static final long MAX_PLAUSIBLE_DURATION_SECONDS = 30L * 24 * 3600;

	static RecordLookupWindow forActivity(Activity activity) {
		if (activity == null || activity.getStartDate() == null) {
			return null;
		}
		// Wall-clock elapsed covers pauses; older rows never got it and fall back to moving time
		// (see Activity.elapsedSeconds's own comment on never treating null as zero).
		int duration = activity.getElapsedSeconds() != null ? activity.getElapsedSeconds() : activity.getMovingTime();
		if (duration <= 0 || duration > MAX_PLAUSIBLE_DURATION_SECONDS) {
			return null;
		}
		// +1h back for skew, 2x duration forward so a stream with pauses recorded against its
		// wall clock (ts spread far wider than moving time) still fits.
		return new RecordLookupWindow(activity.getStartDate().minus(SKEW_MARGIN),
				activity.getStartDate().plusSeconds(2L * duration + SKEW_MARGIN.toSeconds()));
	}
}
