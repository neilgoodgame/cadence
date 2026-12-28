package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryCalculator;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import org.assertj.core.api.SoftAssertions;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

class RunningPowerCapIntegrationTest extends IntegrationTest {
	@Autowired private UserRepository users;
	@Autowired private ThresholdHistoryRepository history;
	@Autowired private ActivityRepository activities;
	@Autowired private RecordRepository records;
	@Autowired private ActivityPostProcessingService processing;
	@Autowired private BestEffortRepository efforts;
	@Autowired private DurationCurveRepository curves;
	@Autowired private ThresholdHistoryCalculator thresholds;
	@Autowired private ActivityIntensityHistogramService histograms;
	@Autowired private ActivityDurabilityRepository durability;

	private Activity spikyActivity(Sport sport, LocalDate day, int seconds) {
		User athlete = new User();
		athlete.setEmail("power-cap-" + sport.name() + "@example.cc");
		athlete.setName("Runner");
		athlete.setPassword("unused");
		athlete.setCriticalRunPower(300);
		// Include the first minute in decoupling coverage.
		athlete.setDecouplingWarmupMinutes(0);
		athlete = users.save(athlete);
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setName("Spiky session");
		activity.setSport(sport);
		activity.setMovingTime(seconds);
		activity.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
		activity = activities.save(activity);
		var samples = new ArrayList<Record>();
		for (int t = 0; t < seconds; t++) {
			Record sample = new Record();
			sample.setActivity(activity);
			sample.setId(new RecordId(activity.getId(), activity.getStartDate().plusSeconds(t)));
			sample.setT(t);
			sample.setPower(t < 60 ? 2000 : 300);
			samples.add(sample);
		}
		records.saveAll(samples);

		return activity;
	}

	@Test
	void cyclingRetainsHighPowerInHistogramAndDurability() {
		Activity ride = spikyActivity(Sport.BIKE, LocalDate.of(2026, 1, 1), 300);
		assertThat(histograms.ensureHistogram(ride, ride.getAthlete()).getPower30s().keySet()).contains(2000);
		processing.recomputePowerHrAndDecoupling(ride.getId(), null);
		assertThat(durability.findByActivityIdOrderByThresholdAscWindowSAsc(ride.getId()))
				.filteredOn(row -> row.getThreshold() == 0 && row.getWindowS() == 300)
				.extracting(ActivityDurability::getPower).containsExactly(640);
	}

	// Same historical stream as Django's test_running_power_cap.py (#628, #752).
	@Test
	void spikesAreMissingSamplesAcrossRunningPowerCalculations() {
		LocalDate day = LocalDate.of(2026, 1, 1);
		Activity run = spikyActivity(Sport.RUN, day, 3600);
		User athlete = users.findById(run.getAthlete().getId()).orElseThrow();
		ThresholdHistory power = new ThresholdHistory();
		power.setAthlete(athlete);
		power.setField(ThresholdField.CRITICAL_RUN_POWER);
		power.setValueNumeric(300);
		power.setEffectiveFrom(day);
		power.setCurrentFrom(day);
		history.save(power);
		// Read before recomputation populates the histogram from the derived stats path.
		var histogram = histograms.ensureHistogram(run, athlete);
		processing.recomputeDurationCurveAndBestEfforts(run.getId());
		processing.recomputePowerHrAndDecoupling(run.getId(), null);
		run = activities.findById(run.getId()).orElseThrow();
		var checks = new SoftAssertions();
		checks.assertThat(java.util.Collections.max(histogram.getPower30s().keySet())).isEqualTo(300);
		checks.assertThat(run.getDecouplingPowerCoveragePct()).isEqualTo(98.0);
		checks.assertThat(durability.findByActivityIdOrderByThresholdAscWindowSAsc(run.getId()))
				.filteredOn(row -> row.getThreshold() == 0)
				.extracting(ActivityDurability::getPower).containsExactly(300, 300, 295);
		checks.assertAll();
		assertThat(run.getNormPower()).isEqualTo(299);
		assertThat(run.getTss()).isEqualTo(99);
		assertThat(efforts.findByAthleteIdAndKindAndWindowAndActivityId(
				athlete.getId(), BestEffortKind.RUNNING_POWER, "1min", run.getId()).orElseThrow().getValue())
				.isEqualTo(300);
		assertThat(curves.findByActivityIdAndMetric(run.getId(), DurationCurveMetric.POWER)
				.orElseThrow().getPoints()).containsEntry("60", 300.0).containsEntry("3600", 295.0);
		assertThat(thresholds.currentWindowValue(athlete, ThresholdField.CRITICAL_RUN_POWER, day)
				.impliedValue()).isEqualTo(295);
	}
}
