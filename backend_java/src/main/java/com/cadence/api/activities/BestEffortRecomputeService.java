package com.cadence.api.activities;

import com.cadence.api.activities.calc.RunningPowerSanitizer;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.util.List;
import java.util.function.BiConsumer;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

@Service
public class BestEffortRecomputeService {

	private final ActivityRepository activityRepository;
	private final RecordRepository recordRepository;
	private final BestEffortRepository bestEffortRepository;
	private final BestEffortComputeService computeService;
	private final UserRepository userRepository;
	private final TransactionTemplate tx;

	public BestEffortRecomputeService(ActivityRepository activityRepository,
			RecordRepository recordRepository, BestEffortRepository bestEffortRepository,
			BestEffortComputeService computeService, UserRepository userRepository,
			PlatformTransactionManager tm) {
		this.activityRepository = activityRepository;
		this.recordRepository = recordRepository;
		this.bestEffortRepository = bestEffortRepository;
		this.computeService = computeService;
		this.userRepository = userRepository;
		this.tx = new TransactionTemplate(tm);
	}

	/**
	 * Trim existing records to the athlete's current per-kind top-N (see
	 * {@link User#getBestEffortTopNForKind}) without re-reading activity data. Use this when a
	 * limit has decreased; each kind's own trim already no-ops when its effective topN is 0
	 * (unlimited), so a mix of some kinds unlimited and others capped trims exactly the capped
	 * ones.
	 */
	public void trimAll(User athlete) {
		tx.execute(status -> {
			for (BestEffortWindows.PowerWindow w : BestEffortWindows.HR_BEST_EFFORT_WINDOWS) {
				computeService.trim(athlete.getId(), BestEffortKind.RUNNING_HR, w.label(), false,
						athlete.getBestEffortTopNForKind(BestEffortKind.RUNNING_HR));
				computeService.trim(athlete.getId(), BestEffortKind.CYCLING_HR, w.label(), false,
						athlete.getBestEffortTopNForKind(BestEffortKind.CYCLING_HR));
			}
			for (BestEffortWindows.PowerWindow w : BestEffortWindows.POWER_BEST_EFFORT_WINDOWS) {
				computeService.trim(athlete.getId(), BestEffortKind.RUNNING_POWER, w.label(), false,
						athlete.getBestEffortTopNForKind(BestEffortKind.RUNNING_POWER));
				computeService.trim(athlete.getId(), BestEffortKind.CYCLING_POWER, w.label(), false,
						athlete.getBestEffortTopNForKind(BestEffortKind.CYCLING_POWER));
			}
			for (BestEffortWindows.PaceDistance d : BestEffortWindows.PACE_BEST_EFFORT_DISTANCES_KM) {
				computeService.trim(athlete.getId(), BestEffortKind.RUNNING_PACE, d.label(), true,
						athlete.getBestEffortTopNForKind(BestEffortKind.RUNNING_PACE));
			}
			return null;
		});
	}

	/** Recompute all kinds for the athlete. Calls onProgress(current, total) after each activity. */
	public int recomputeAll(User athlete, BiConsumer<Integer, Integer> onProgress) {
		String athleteId = athlete.getId();
		tx.execute(status -> { bestEffortRepository.deleteByAthleteId(athleteId); return null; });
		List<String> ids = tx.execute(status ->
				activityRepository.findRecomputeCandidates(athleteId).stream()
						.map(Activity::getId).toList());
		if (ids == null) return 0;
		for (int i = 0; i < ids.size(); i++) {
			processById(ids.get(i), athleteId, null);
			if (onProgress != null) onProgress.accept(i + 1, ids.size());
		}
		return ids.size();
	}

	/** Issue #501: on-demand recompute for one activity, every kind - reused by
	 * ActivityPostProcessingService after a merge rewrites this activity's Record stream.
	 * Unlike {@link #recomputeAll}, does NOT delete the athlete's existing BestEffort rows first -
	 * {@link BestEffortComputeService#computeForActivity} already upserts just this activity's own
	 * rows and trims the window, so every other activity's rows are left untouched. */
	public void recomputeForActivity(String activityId) {
		Activity activity = activityRepository.findById(activityId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		processById(activityId, activity.getAthlete().getId(), null);
	}

	/** Recompute a single kind for the athlete. Calls onProgress(current, total) after each activity. */
	public int recompute(User athlete, BestEffortKind kind, BiConsumer<Integer, Integer> onProgress) {
		String athleteId = athlete.getId();
		tx.execute(status -> { bestEffortRepository.deleteByAthleteIdAndKind(athleteId, kind); return null; });
		Sport requiredSport = sportForKind(kind);
		List<String> ids = tx.execute(status ->
				activityRepository.findRecomputeCandidates(athleteId).stream()
						.filter(a -> a.getSport() == requiredSport)
						.map(Activity::getId).toList());
		if (ids == null) return 0;
		for (int i = 0; i < ids.size(); i++) {
			processById(ids.get(i), athleteId, kind);
			if (onProgress != null) onProgress.accept(i + 1, ids.size());
		}
		return ids.size();
	}

	private void processById(String activityId, String athleteId, BestEffortKind kind) {
		tx.execute(status -> {
			Activity activity = activityRepository.findById(activityId).orElse(null);
			if (activity == null) return null;
			User athlete = userRepository.findById(athleteId).orElse(null);
			if (athlete == null) return null;
			List<Record> records = recordRepository.findByActivityIdOrderByT(activityId);
			if (records.isEmpty()) return null;
			List<Integer> powerSeries = RunningPowerSanitizer.sanitize(
					records.stream().map(Record::getPower).toList(), activity.getSport(), athlete.getMaxRunningPowerWatts());
			List<Integer> hrSeries = records.stream().map(Record::getHeartrateForStats).toList();
			List<Integer> tSeries = records.stream().map(Record::getT).toList();
			List<Double> distanceSeries = records.stream().map(Record::getDistanceKm).toList();
			List<Boolean> hrExcluded = records.stream().map(Record::isHrExcluded).toList();
			if (kind == null) {
				computeService.computeForActivity(activity, athlete, powerSeries, hrSeries, tSeries, distanceSeries,
						hrExcluded);
			} else {
				computeService.computeForActivity(activity, athlete, kind, powerSeries, hrSeries, tSeries, distanceSeries,
						hrExcluded);
			}
			return null;
		});
	}

	private Sport sportForKind(BestEffortKind kind) {
		return switch (kind) {
			case CYCLING_HR, CYCLING_POWER -> Sport.BIKE;
			case RUNNING_HR, RUNNING_POWER, RUNNING_PACE -> Sport.RUN;
		};
	}
}
