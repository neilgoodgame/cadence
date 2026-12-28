package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.cadence.api.athletes.DecayLoadService;
import com.cadence.api.athletes.ExcludedThresholdCandidateRepository;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ThresholdHistoryService;
import com.cadence.api.athletes.ThresholdSuggestionService;
import com.cadence.api.athletes.ZoneService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.users.User;
import com.cadence.api.workouts.WorkoutAutoMatchService;
import java.time.Instant;
import java.util.EnumSet;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

/** Issue #732: a stream edit rebuilds only the threshold ledgers that stream can change. Mirrors
 * Django's activities/tests/test_stream_edit_threshold_scope.py. */
class StreamEditThresholdScopeTest {

	private final ThresholdHistoryRepository history = mock(ThresholdHistoryRepository.class);
	private final ActivityRepository activityRepository = mock(ActivityRepository.class);
	private final ActivityService activityService = mock(ActivityService.class);
	private final ActivityIntensityHistogramService histogramService = mock(ActivityIntensityHistogramService.class);
	private final ExcludedThresholdCandidateRepository exclusions = mock(ExcludedThresholdCandidateRepository.class);
	private final ActivityPostProcessingService service = new ActivityPostProcessingService(activityRepository, activityService,
			mock(DerivedStatsRecomputeService.class), mock(DurationCurveRecomputeService.class),
			mock(BestEffortRecomputeService.class), mock(WorkoutAutoMatchService.class), mock(ThresholdHistoryService.class),
			mock(ThresholdSuggestionService.class), mock(DeferredThresholdRebuild.class),
			new DecayLoadService(activityRepository, histogramService, mock(ZoneService.class), exclusions,
					history));

	@SuppressWarnings("unchecked")
	private Set<ThresholdField> rebuilt(Sport sport, boolean power, boolean decay, Integer lthr, String stream) {
		return rebuilt(sport, power, decay, lthr, stream, 250);
	}

	private Set<ThresholdField> rebuilt(Sport sport, boolean power, boolean decay, Integer lthr, String stream,
			Integer criticalRunPower) {
		User athlete = new User();
		athlete.setThresholdDecayEnabled(decay);
		athlete.setLthr(lthr);
		athlete.setCriticalRunPower(criticalRunPower);
		when(history.firstMeasuredPower(any(), eq(ThresholdField.CRITICAL_RUN_POWER)))
				.thenReturn(Optional.ofNullable(criticalRunPower));
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(sport);
		activity.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		when(activityRepository.findById("act_scope")).thenReturn(Optional.of(activity));
		ActivityIntensityHistogram histogram = new ActivityIntensityHistogram("act_scope");
		histogram.setPower30s(power ? Map.of(250, 60) : null);
		histogram.setHeartrate(Map.of(150, 60));
		when(histogramService.ensureHistogram(activity, athlete)).thenReturn(histogram);

		service.recomputeAfterStreamEdit("act_scope", stream);

		ArgumentCaptor<Set<ThresholdField>> fields = ArgumentCaptor.forClass(Set.class);
		verify(activityService).recomputeAfterDuplicateChange(eq(athlete), fields.capture(), any(java.time.LocalDate.class));
		return fields.getValue();
	}

	@Test
	void aHeartRateEditRebuildsNothingWhenTheActivityHasPower() {
		assertThat(rebuilt(Sport.BIKE, true, true, 165, "heartrate")).isEmpty();
	}

	@Test
	void aHeartRateEditRebuildsTheSportWhenHeartRateFeedsTheDecayLoad() {
		assertThat(rebuilt(Sport.RUN, false, true, 165, "heartrate"))
				.isEqualTo(EnumSet.of(ThresholdField.CRITICAL_RUN_POWER, ThresholdField.THRESHOLD_PACE));
	}

	@Test
	void aHeartRateEditOnARunWithPowerRebuildsNothingWhenThereIsCriticalRunPower() {
		assertThat(rebuilt(Sport.RUN, true, true, 165, "heartrate")).isEmpty();
	}

	@Test
	void aHeartRateEditOnARunWithPowerRebuildsPaceWhenThereIsNoCriticalRunPower() {
		// Pace load is run power against critical run power: with none, it counts heart rate.
		assertThat(rebuilt(Sport.RUN, true, true, 165, "heartrate", null)).containsExactly(ThresholdField.THRESHOLD_PACE);
	}

	@Test
	void anExcludedActivityCountsThroughItsHeartRate() {
		// An unsaved activity's id is null, so that is the id the exclusion names.
		when(exclusions.findActivityIdsByAthleteIdAndField(any(), eq(ThresholdField.FTP)))
				.thenReturn(java.util.Collections.singletonList(null));
		assertThat(rebuilt(Sport.BIKE, true, true, 165, "heartrate")).containsExactly(ThresholdField.FTP);
	}

	@Test
	void aHeartRateEditRebuildsNothingWithDecayOff() {
		assertThat(rebuilt(Sport.RUN, false, false, 165, "heartrate")).isEmpty();
	}

	@Test
	void aHeartRateEditRebuildsNothingWithoutAnLthr() {
		assertThat(rebuilt(Sport.RUN, false, true, null, "heartrate")).isEmpty();
	}

	@Test
	void aPowerEditRebuildsTheActivitysOwnSport() {
		assertThat(rebuilt(Sport.BIKE, true, true, 165, "power")).containsExactly(ThresholdField.FTP);
	}

	@Test
	void aCadenceEditRebuildsNothing() {
		assertThat(rebuilt(Sport.RUN, true, true, 165, "cadence")).isEmpty();
	}
}
