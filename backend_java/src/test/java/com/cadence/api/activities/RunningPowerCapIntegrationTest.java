package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistoryCalculator;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

class RunningPowerCapIntegrationTest extends IntegrationTest {
	@Autowired private UserRepository users;
	@Autowired private ActivityRepository activities;
	@Autowired private RecordRepository records;
	@Autowired private ActivityPostProcessingService processing;
	@Autowired private BestEffortRepository efforts;
	@Autowired private DurationCurveRepository curves;
	@Autowired private ThresholdHistoryCalculator thresholds;

	// Same historical stream as Django's test_running_power_cap.py (#628).
	@Test
	void spikesAreMissingSamplesAcrossRunningPowerCalculations() {
		User athlete = new User();
		athlete.setEmail("run-cap-628@example.cc");
		athlete.setName("Runner");
		athlete.setPassword("unused");
		athlete.setCriticalRunPower(300);
		athlete = users.save(athlete);
		LocalDate day = LocalDate.of(2026, 1, 1);
		Activity run = new Activity();
		run.setAthlete(athlete);
		run.setName("Spiky run");
		run.setSport(Sport.RUN);
		run.setMovingTime(3600);
		run.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
		run = activities.save(run);
		var samples = new ArrayList<Record>();
		for (int t = 0; t < 3600; t++) {
			Record sample = new Record();
			sample.setActivity(run);
			sample.setId(new RecordId(run.getId(), run.getStartDate().plusSeconds(t)));
			sample.setT(t);
			sample.setPower(t < 60 ? 2000 : 300);
			samples.add(sample);
		}
		records.saveAll(samples);

		processing.recomputeDurationCurveAndBestEfforts(run.getId());
		processing.recomputePowerHrAndDecoupling(run.getId(), null);
		run = activities.findById(run.getId()).orElseThrow();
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
