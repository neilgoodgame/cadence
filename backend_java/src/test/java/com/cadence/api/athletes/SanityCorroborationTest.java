package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.LocalDate;
import org.junit.jupiter.api.Test;

/** Issue #631. Mirrors the Python backend's athletes/test_threshold_decay.py SanityCorroborationTests. */
class SanityCorroborationTest {

	private static final LocalDate D = LocalDate.of(2026, 1, 1);

	@Test
	void needsTwoOtherAgreeingEffortsInTheWindow() {
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 190);
		assertThat(c.corroboratesUpward(D.plusDays(1), 209, 59.0, false)).isFalse(); // only one
		c.add(D.plusDays(1), 200);
		assertThat(c.corroboratesUpward(D.plusDays(2), 209, 59.0, false)).isTrue();
	}

	@Test
	void ignoresEffortsOutsideTheBandOfTheCandidate() {
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 59);
		c.add(D, 100);
		assertThat(c.corroboratesUpward(D.plusDays(1), 209, 59.0, false)).isFalse();
	}

	@Test
	void agreementIsMeasuredAgainstTheLowerValue() {
		// 80 W is 23.5% of 340 W but 31% of 260 W - outside a 30% band, whichever is the candidate.
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 260);
		c.add(D, 260);
		assertThat(c.corroboratesUpward(D.plusDays(1), 340, 200.0, false)).isFalse();
		c = new SanityCorroboration(112, 30);
		c.add(D, 340);
		c.add(D, 340);
		assertThat(c.corroboratesUpward(D.plusDays(1), 260, 200.0, false)).isFalse();
	}

	@Test
	void forgetsEffortsThatHaveLeftTheWindow() {
		SanityCorroboration c = new SanityCorroboration(10, 30);
		c.add(D, 200);
		c.add(D.plusDays(1), 200);
		// Day 11 is the window's strict cutoff for day 1's efforts, same as the replay window.
		assertThat(c.corroboratesUpward(D.plusDays(10), 209, 59.0, false)).isFalse();
	}

	@Test
	void neverCorroboratesDownward() {
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 100);
		c.add(D, 100);
		assertThat(c.corroboratesUpward(D.plusDays(1), 100, 250.0, false)).isFalse();
	}

	@Test
	void upwardMeansFasterForPace() {
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 270);
		c.add(D, 275);
		// 270 s/km against a 420 s/km reference is a big improvement - corroborated.
		assertThat(c.corroboratesUpward(D.plusDays(1), 272, 420.0, true)).isTrue();
		// And slower is downward, whatever agrees with it.
		c.add(D, 600);
		c.add(D, 610);
		assertThat(c.corroboratesUpward(D.plusDays(1), 605, 420.0, true)).isFalse();
	}

	@Test
	void noReferenceMeansNothingToCorroborate() {
		SanityCorroboration c = new SanityCorroboration(112, 30);
		c.add(D, 200);
		c.add(D, 200);
		assertThat(c.corroboratesUpward(D.plusDays(1), 200, null, false)).isFalse();
		assertThat(c.corroboratesUpward(D.plusDays(1), 200, 0.0, false)).isFalse();
	}
}
