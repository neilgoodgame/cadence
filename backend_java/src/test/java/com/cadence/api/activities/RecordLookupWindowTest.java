package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Instant;
import org.junit.jupiter.api.Test;

/**
 * Issue #699 review: the window builder's exact bounds and its no-window branches. The
 * integration tests only check that *a* ts range reaches SQL; a window that quietly grew to
 * cover everything would keep the pruned statement shape while pruning nothing, so the bounds
 * themselves are pinned here. (Plain JUnit - no Spring, no database.)
 */
class RecordLookupWindowTest {

	private static Activity activity(Instant start, int movingTime, Integer elapsedSeconds) {
		Activity activity = new Activity();
		activity.setStartDate(start);
		activity.setMovingTime(movingTime);
		activity.setElapsedSeconds(elapsedSeconds);
		return activity;
	}

	@Test
	void noWindowWithoutATrustworthyStartOrDuration() {
		Instant start = Instant.parse("2026-06-06T16:08:33Z");
		assertThat(RecordLookupWindow.forActivity(null)).isNull();
		assertThat(RecordLookupWindow.forActivity(activity(null, 3600, null))).isNull();
		// A null-elapsed activity with no moving time has no trustworthy window; neither does a
		// negative duration (corrupt row), nor one longer than any real activity could be.
		assertThat(RecordLookupWindow.forActivity(activity(start, 0, null))).isNull();
		assertThat(RecordLookupWindow.forActivity(activity(start, -5, null))).isNull();
		assertThat(RecordLookupWindow.forActivity(activity(start, 31 * 24 * 3600, null))).isNull();
	}

	@Test
	void windowReachesOneHourBeyondTwiceTheWallClockDuration() {
		Instant start = Instant.parse("2026-06-06T16:08:33Z");
		// The staging anomaly ride: 20313 s with elapsed recorded. 2x that plus the 1 h skew
		// margin ends mid-morning of the next day - still one or two monthly partitions, not 71.
		var window = RecordLookupWindow.forActivity(activity(start, 20313, 20313));
		assertThat(window).isNotNull();
		assertThat(window.startInclusive()).isEqualTo(start.minusSeconds(3600));
		assertThat(window.endExclusive()).isEqualTo(start.plusSeconds(2L * 20313 + 3600));
	}

	@Test
	void nullElapsedFallsBackToMovingTime() {
		Instant start = Instant.parse("2026-06-06T16:08:33Z");
		var withElapsed = RecordLookupWindow.forActivity(activity(start, 1800, 3600));
		var nullElapsed = RecordLookupWindow.forActivity(activity(start, 1800, null));
		assertThat(nullElapsed).isNotNull();
		// Historical rows must widen toward the wall clock, never narrow the window below
		// 2 x moving time + the skew margin - that is what keeps paused streams inside.
		assertThat(nullElapsed.endExclusive()).isEqualTo(start.plusSeconds(2L * 1800 + 3600));
		assertThat(withElapsed.endExclusive()).isAfter(nullElapsed.endExclusive());
	}

	@Test
	void windowCoversModeratePauseDriftAndBiggerSpreadsBelongToFallback() {
		Instant start = Instant.parse("2026-06-06T16:08:33Z");
		var window = RecordLookupWindow.forActivity(activity(start, 2000, null));
		assertThat(window).isNotNull();
		// A pause roughly as long as the stream (1:30 wall spread over 2000 moving seconds)
		// stays inside 2 x 2000 s + 1 h, as intended.
		assertThat(window.endExclusive()).isAfter(start.plusSeconds(90 * 60));
		// A 3 h spread on the same activity does NOT fit the window - that is the caller's
		// short-result fallback's job (RecordTsWindowIntegrationTest pins that round trip);
		// the window is generous, not all-covering.
		assertThat(window.endExclusive()).isBefore(start.plusSeconds(3 * 3600));
	}
}
