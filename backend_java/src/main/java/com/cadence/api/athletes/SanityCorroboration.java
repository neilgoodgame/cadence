package com.cadence.api.athletes;

import java.time.LocalDate;
import java.util.ArrayDeque;
import java.util.Deque;

/**
 * Issue #631: lets an upward sanity-band outlier through when other recent efforts agree with
 * it, so a stale or junk-low sanity reference can't lock a threshold field forever.
 *
 * <p>Without this, the band is checked against a reference that only moves when a candidate
 * passes the band. A low first value (an easy 5 km spin seeding FTP at 58 W) then rejects every
 * real effort that is more than sanityPct above it, for the rest of the athlete's history. A
 * single corrupt spike (an uncalibrated Concept2 ride) still fails here, because nothing else
 * agrees with it. Several efforts at a similar level are taken as evidence of a real change
 * instead. The tracker can't tell independent efforts from one faulty sensor read repeatedly (an
 * undetected duplicate, a stuck or miscalibrated meter), so a corroborated jump is never silent:
 * candidateStatuses reports it as CORROBORATED, where it can be reviewed and excluded
 * (ExcludedThresholdCandidate).
 *
 * <p>Upward only (the caller checks the direction with the field's own "better" rule). A run of
 * low values is far more often dropouts or a missing power source than real detraining, and a
 * real drop is what decay and manual entries are for.
 *
 * <p>Feed it every activity with an implied value, in date order. Rejected ones count too, since
 * they're exactly the evidence that matters here. For each activity, call {@link #count} before
 * {@link #add}, so an activity never corroborates itself. Python twin:
 * threshold_decay.SanityCorroboration.
 */
final class SanityCorroboration {

	/** How many *other* efforts must agree before an upward outlier qualifies. */
	static final int MIN_AGREEING = 2;

	private record Effort(LocalDate date, double value) {
	}

	private final int windowDays;
	private final int sanityPct;
	private final Deque<Effort> recent = new ArrayDeque<>();

	SanityCorroboration(int windowDays, int sanityPct) {
		this.windowDays = windowDays;
		this.sanityPct = sanityPct;
	}

	void add(LocalDate date, double value) {
		recent.addLast(new Effort(date, value));
	}

	/** How many efforts already added, dated within the trailing window ending {@code date}, lie
	 * within sanityPct of {@code value}. The spread is measured relative to the lower of the two
	 * values, so agreement is symmetric and a high candidate can't widen its own band (at 30%,
	 * 340 W and 260 W don't agree: 80 W is 31% of 260 W). */
	int count(LocalDate date, double value) {
		LocalDate cutoff = date.minusDays(windowDays);
		while (!recent.isEmpty() && !recent.peekFirst().date().isAfter(cutoff)) {
			recent.removeFirst();
		}
		double limit = sanityPct / 100.0;
		int agreeing = 0;
		for (Effort effort : recent) {
			if (Math.abs(effort.value() - value) / Math.min(effort.value(), value) <= limit) {
				agreeing++;
			}
		}
		return agreeing;
	}

	/** Whether {@code value}, dated {@code date}, is an upward outlier relative to {@code
	 * referenceValue} that enough recent efforts agree with. False with no usable reference, since
	 * the band itself already passes everything then. {@code lowerIsBetter} is the field's own
	 * direction (threshold pace in seconds/km). */
	boolean corroboratesUpward(LocalDate date, double value, Double referenceValue, boolean lowerIsBetter) {
		if (referenceValue == null || referenceValue == 0) {
			return false;
		}
		boolean upward = lowerIsBetter ? value < referenceValue : value > referenceValue;
		return upward && count(date, value) >= MIN_AGREEING;
	}
}
