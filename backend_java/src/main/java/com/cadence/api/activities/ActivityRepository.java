package com.cadence.api.activities;

import java.time.Instant;
import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.JpaSpecificationExecutor;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface ActivityRepository extends JpaRepository<Activity, String>, JpaSpecificationExecutor<Activity> {

	// Multisport children are excluded: the parent already carries the sum of its legs' TSS,
	// so counting both would double the training load. Duplicate recordings are excluded for
	// the same reason: only the designated primary counts - unless includeDuplicates overrides
	// that (issue #498's MCP get_fitness_trend ad-hoc inspection; every other caller passes
	// false).
	@Query("select a.startDate, a.tss from Activity a where a.athlete.id = :athleteId and a.startDate >= :start and a.startDate < :end "
			+ "and a.parentActivity is null and (:includeDuplicates = true or a.primaryActivity is null)")
	List<Object[]> findStartDatesAndTssInRange(@Param("athleteId") String athleteId, @Param("start") Instant start,
			@Param("end") Instant end, @Param("includeDuplicates") boolean includeDuplicates);

	// FitnessService's per-sport fitness trend (e.g. a bike-only CTL to compare against FTP,
	// independent of running load) - same multisport/duplicate exclusion as the combined query
	// above, scoped to one sport.
	@Query("select a.startDate, a.tss from Activity a where a.athlete.id = :athleteId and a.sport = :sport "
			+ "and a.startDate >= :start and a.startDate < :end and a.parentActivity is null "
			+ "and (:includeDuplicates = true or a.primaryActivity is null)")
	List<Object[]> findStartDatesAndTssInRangeForSport(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport, @Param("start") Instant start,
			@Param("end") Instant end, @Param("includeDuplicates") boolean includeDuplicates);

	// Issue #487: FitnessService's above-Z2 fitness trend (DecayLoadService#aboveZ2LoadForActivity
	// needs the full entity, not just startDate/tss) - same sport/multisport/duplicate exclusion
	// as findStartDatesAndTssInRangeForSport above.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = :sport "
			+ "and a.startDate >= :start and a.startDate < :end and a.parentActivity is null "
			+ "and (:includeDuplicates = true or a.primaryActivity is null) order by a.startDate")
	List<Activity> findForSportRange(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport, @Param("start") Instant start,
			@Param("end") Instant end, @Param("includeDuplicates") boolean includeDuplicates);

	// Issue #540 (phase 5): AgreementTrendService's candidate pool - same multisport-child/
	// duplicate exclusion as findForSportRange above, but the sport filter is optional (a
	// heartrate/cadence trend spans every sport unless the caller narrows one).
	@Query("select a from Activity a where a.athlete.id = :athleteId "
			+ "and a.startDate >= :start and a.startDate < :end and a.parentActivity is null "
			+ "and (:sport is null or a.sport = :sport) "
			+ "and (:includeDuplicates = true or a.primaryActivity is null) order by a.startDate")
	List<Activity> findForAgreementTrend(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport, @Param("start") Instant start,
			@Param("end") Instant end, @Param("includeDuplicates") boolean includeDuplicates);

	@Query("select min(a.startDate) from Activity a where a.athlete.id = :athleteId")
	Optional<Instant> findEarliestStartDate(@Param("athleteId") String athleteId);

	// ThresholdHistoryService.recordManualValue's backdating lower bound (issue #493) - a manual
	// edit can't be dated before the athlete's first activity of the field's own sport.
	@Query("select min(a.startDate) from Activity a where a.athlete.id = :athleteId and a.sport = :sport")
	Optional<Instant> findEarliestStartDateForSport(
			@Param("athleteId") String athleteId, @Param("sport") com.cadence.api.common.domain.Sport sport);

	@Query("select max(a.startDate) from Activity a where a.athlete.id = :athleteId")
	Optional<Instant> findLatestStartDate(@Param("athleteId") String athleteId);

	@Query("select a from Activity a where a.athlete.id = :athleteId and a.startDate >= :start and a.startDate < :end "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and not exists (select 1 from ScheduledWorkout sw where sw.activity = a)")
	List<Activity> findUnplannedInRange(@Param("athleteId") String athleteId, @Param("start") Instant start, @Param("end") Instant end);

	// RaceBlockService's weekly aggregates and key-session candidate window - same multisport/
	// duplicate exclusion as findStartDatesAndTssInRange above, full entities rather than just
	// (startDate, tss).
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.startDate >= :start and a.startDate < :end "
			+ "and a.parentActivity is null and a.primaryActivity is null order by a.startDate")
	List<Activity> findForWeekRange(@Param("athleteId") String athleteId, @Param("start") Instant start, @Param("end") Instant end);

	// RaceBlockService's sweat-rate estimate - hydration-logged runs of 60 minutes or more.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = com.cadence.api.common.domain.Sport.RUN "
			+ "and a.movingTime >= 3600 and a.startWeightKg is not null and a.endWeightKg is not null and a.fluidsMl is not null")
	List<Activity> findForSweatRate(@Param("athleteId") String athleteId);

	List<Activity> findByWorkoutId(String workoutId);

	// WorkoutMatchScanService's candidate pool - same athlete, same sport as the workout being
	// scanned, not already linked to any workout. A real query against the whole table, so it
	// doesn't share the truncated-history gap an ad-hoc paginated search would have.
	List<Activity> findByAthleteIdAndSportAndWorkoutIsNull(String athleteId, com.cadence.api.common.domain.Sport sport);

	// Ownership check for the zones endpoint's optional ?activityId= scoping (AthleteController)
	// - confirms the activity actually belongs to the athlete being queried before using its
	// threshold snapshot as the zone reference.
	Optional<Activity> findByIdAndAthleteId(String id, String athleteId);

	// Unlike list()/findRecomputeCandidates, multisport children and duplicate recordings are
	// NOT filtered out here - a full data export must include every activity row, since silently
	// dropping them would understate the athlete's own data.
	List<Activity> findByAthleteIdOrderByStartDate(String athleteId);

	/** Issue #636: the athlete's same-sport, non-duplicate activities in [start, end), most recent first - the
	 * pooled-fit fallback for ActivityStreamFlagService's HR model. */
	List<Activity> findTop10ByAthleteIdAndSportAndStartDateGreaterThanEqualAndStartDateLessThanAndPrimaryActivityIsNullAndIdNotOrderByStartDateDesc(
			String athleteId, com.cadence.api.common.domain.Sport sport, Instant start, Instant end, String excludedId);

	// Export's sport filter - a multisport parent's own sport is MULTISPORT, not e.g. BIKE, so
	// this naturally excludes multisport parents while still including individual matching legs.
	// See ExportWriter.writeActivities.
	List<Activity> findByAthleteIdAndSportOrderByStartDate(String athleteId, com.cadence.api.common.domain.Sport sport);

	// Export's "counts" metadata block - same filtered scope as the two finders above, just a
	// count instead of materializing every row.
	long countByAthleteId(String athleteId);

	long countByAthleteIdAndSport(String athleteId, com.cadence.api.common.domain.Sport sport);

	@Query("select a from Activity a where a.athlete.id = :athleteId and a.parentActivity is null and a.primaryActivity is null")
	List<Activity> findRecomputeCandidates(@Param("athleteId") String athleteId);

	// recomputeAfterDuplicateChange's from-date variant (issue #545) - same multisport/duplicate
	// exclusion as findRecomputeCandidates above, scoped to activities on/after the earliest
	// changed activity's date: a duplicate-status change can only alter the ledger (and thus any
	// rating) from that date onward, so earlier activities keep their stored TSS/intensity. Also
	// leaves out multisport/transition containers (issue #648): their TSS is the sum of their legs'
	// (PostProcessNewActivityTasklet), which rating their own mixed-sport stream would overwrite.
	// Exactly the set countRecomputeCandidatesAfter counts, so the merge preview's "N activities
	// affected" is the job's progress total. Django's _tss_candidates_from selects the same set.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and a.sport not in (com.cadence.api.common.domain.Sport.MULTISPORT, "
			+ "com.cadence.api.common.domain.Sport.TRANSITION)")
	List<Activity> findRecomputeCandidatesAfter(@Param("athleteId") String athleteId, @Param("start") Instant start);

	// findRecomputeCandidatesAfter's ids only - ThresholdRebuildJobService re-rates them in
	// batches (issue #648). The same criteria; keep the two in step.
	@Query("select a.id from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and a.sport not in (com.cadence.api.common.domain.Sport.MULTISPORT, "
			+ "com.cadence.api.common.domain.Sport.TRANSITION) order by a.startDate")
	List<String> findRecomputeCandidateIdsAfter(@Param("athleteId") String athleteId, @Param("start") Instant start);

	// One batch of those ids, the criteria applied again - an activity hidden as a duplicate since
	// the ids were read drops out rather than being re-rated. The same criteria; keep them in step.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and a.sport not in (com.cadence.api.common.domain.Sport.MULTISPORT, "
			+ "com.cadence.api.common.domain.Sport.TRANSITION) and a.id in :ids order by a.startDate")
	List<Activity> findRecomputeCandidatesAfterIn(@Param("athleteId") String athleteId, @Param("start") Instant start,
			@Param("ids") java.util.Collection<String> ids);

	// The merge preview's "N activities affected" count (issue #648), without loading anything:
	// the set findRecomputeCandidatesAfter returns.
	@Query("select count(a) from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and a.sport not in (com.cadence.api.common.domain.Sport.MULTISPORT, "
			+ "com.cadence.api.common.domain.Sport.TRANSITION)")
	long countRecomputeCandidatesAfter(@Param("athleteId") String athleteId, @Param("start") Instant start);

	// As countRecomputeCandidatesAfter, leaving one activity out - the merge preview's count with
	// the source hidden (issue #648). The same criteria, so the two counts can't drift apart.
	@Query("select count(a) from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null "
			+ "and a.sport not in (com.cadence.api.common.domain.Sport.MULTISPORT, "
			+ "com.cadence.api.common.domain.Sport.TRANSITION) and a.id <> :excludedId")
	long countRecomputeCandidatesAfterExcluding(@Param("athleteId") String athleteId, @Param("start") Instant start,
			@Param("excludedId") String excludedId);

	// As findRecomputeCandidatesAfter, one sport only (issue #616): a threshold exclusion changes
	// one field's ledger, which only that field's sport is rated against.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.startDate >= :start "
			+ "and a.sport = :sport and a.parentActivity is null and a.primaryActivity is null")
	List<Activity> findRecomputeCandidatesAfterForSport(@Param("athleteId") String athleteId,
			@Param("start") Instant start, @Param("sport") com.cadence.api.common.domain.Sport sport);

	// ThresholdHistoryService.recordManualValue's re-rate hook after a manual threshold edit -
	// same multisport/duplicate exclusion as findRecomputeCandidates above, scoped to the one
	// sport the edited field applies to and only activities on/after the edit's effective date
	// (normally just today's).
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = :sport and a.startDate >= :start "
			+ "and a.parentActivity is null and a.primaryActivity is null")
	List<Activity> findForReRateAfterThresholdEdit(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport, @Param("start") Instant start);

	// RecomputeDurabilityRunner's backfill candidate set - optionally scoped to one athlete
	// and/or a start-date cutoff, same (:param is null or ...) optional-filter shape used
	// elsewhere in this repository.
	@Query("select a from Activity a where a.sport in :sports and a.parentActivity is null "
			+ "and (:athleteId is null or a.athlete.id = :athleteId) "
			+ "and (:since is null or a.startDate >= :since) order by a.startDate")
	List<Activity> findDecouplingBackfillCandidates(
			@Param("sports") List<com.cadence.api.common.domain.Sport> sports,
			@Param("athleteId") String athleteId,
			@Param("since") Instant since);

	// DurabilityQueryService's qualified-session pool for one sport, optionally period-cut by
	// `since` (pass Instant.EPOCH for "all time" - simpler than a second derived method for the
	// no-cutoff case, and no real activity predates 1970 either way).
	List<Activity> findByAthleteIdAndSportAndParentActivityIsNullAndDecouplingQualifiedTrueAndStartDateGreaterThanEqualOrderByStartDateAsc(
			String athleteId, com.cadence.api.common.domain.Sport sport, Instant since);

	// Rolling-window threshold determination's cheap day-to-day scan (ThresholdHistoryCalculator.
	// currentWindowValue) - bounded to the trailing window rather than the athlete's full history.
	// A duplicate recording is excluded, same reasoning as findStartDatesAndTssInRange above - a
	// same-ride-twice copy shouldn't get a second shot at becoming/suppressing a threshold
	// candidate the primary already represents (issue #498).
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = :sport "
			+ "and a.primaryActivity is null and a.startDate >= :start and a.startDate < :end order by a.startDate")
	List<Activity> findForThresholdWindow(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport,
			@Param("start") Instant start, @Param("end") Instant end);

	// ThresholdHistoryCalculator.candidateStatuses (issue #498's MCP list_threshold_candidates
	// tool) only: includeDuplicates can override the exclusion above for ad-hoc inspection of a
	// same-ride-twice pair. currentWindowValue and the upcomingDrop near-match rule keep using
	// the always-excluding overload above instead.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = :sport "
			+ "and (:includeDuplicates = true or a.primaryActivity is null) "
			+ "and a.startDate >= :start and a.startDate < :end order by a.startDate")
	List<Activity> findForThresholdWindow(@Param("athleteId") String athleteId,
			@Param("sport") com.cadence.api.common.domain.Sport sport,
			@Param("start") Instant start, @Param("end") Instant end,
			@Param("includeDuplicates") boolean includeDuplicates);

	// ThresholdHistoryCalculator.replayFullHistory's full-history scan - same duplicate exclusion
	// as findForThresholdWindow above, but deliberately a SEPARATE method from
	// findByAthleteIdAndSportOrderByStartDate (export's finder, which must include every row).
	List<Activity> findByAthleteIdAndSportAndPrimaryActivityIsNullOrderByStartDate(
			String athleteId, com.cadence.api.common.domain.Sport sport);

	@Query("select a.id from Activity a where a.parentActivity.id = :parentId order by a.startDate")
	List<String> findChildIds(@Param("parentId") String parentId);

	@Query("select a.id from Activity a where a.primaryActivity.id = :primaryId order by a.startDate")
	List<String> findDuplicateIds(@Param("primaryId") String primaryId);

	// ActivityService.setPrimary's sibling re-pointing (issue #498's MCP write tools) - unlike
	// findDuplicateIds above, this needs full entities to mutate and save, not just ids.
	List<Activity> findByPrimaryActivityId(String primaryActivityId);

	boolean existsByPrimaryActivityId(String primaryActivityId);

	// One bulk statement rather than a derived deleteBy (which would load and delete row by
	// row); the DB-level cascades on record/lap/etc. clean up the dependents either way.
	@Modifying
	@Query("delete from Activity a where a.athlete.id = :athleteId")
	void deleteAllByAthleteId(@Param("athleteId") String athleteId);

	// deleteAllActivities' gear-mileage backout - one row per visible linked activity (bike,
	// UTC date, distance, gear time) rather than one per bike, so the caller can build BOTH the
	// bike totals and #690's per-component windows from the same rows; the caller aggregates
	// per bike, matching the sum of the individually-rounded deltas applyBikeChange/
	// applyShoeChange already applied one activity at a time. Issue #689: the gear time is
	// moving time, or elapsed seconds when it has none - the Activity.gearTimeSeconds rule -
	// rounded and counted per activity in the caller. PR #707 review (finding 1):
	// duplicate-marked activities are excluded - marking already backed their contribution
	// out, so including them here subtracted them a second time. Issue #690 adds the UTC date
	// (the column Java reads activity dates as, see ActivityService.dateOf) so a component's
	// installation windows can be matched per ride.
	@Query(value = "select bike_id, (start_date at time zone 'UTC')::date, distance_km, "
			+ "case when moving_time > 0 then moving_time else coalesce(elapsed_seconds, 0) end "
			+ "from activity where athlete_id = :athleteId and bike_id is not null "
			+ "and primary_activity_id is null", nativeQuery = true)
	List<Object[]> findVisibleBikeGearRowsByAthleteId(@Param("athleteId") String athleteId);

	/** One bike's rows within an installation window (both bounds inclusive; pass a null
	 * upper bound via the second query when no bound is wanted) - #690's create-backfill and
	 * fitted-date re-sync read the window through this. */
	@Query(value = "select bike_id, (start_date at time zone 'UTC')::date, distance_km, "
			+ "case when moving_time > 0 then moving_time else coalesce(elapsed_seconds, 0) end "
			+ "from activity where bike_id = :bikeId and primary_activity_id is null "
			+ "and (start_date at time zone 'UTC')::date >= :from and (start_date at time zone 'UTC')::date <= :to",
			nativeQuery = true)
	List<Object[]> findVisibleBikeGearRowsByBikeSince(@Param("bikeId") String bikeId,
			@Param("from") java.time.LocalDate from, @Param("to") java.time.LocalDate to);

	@Query("select a.shoe.id, a.distanceKm from Activity a where a.athlete.id = :athleteId and a.shoe is not null "
			+ "and a.primaryActivity is null")
	List<Object[]> findShoeIdAndDistanceKmByAthleteId(@Param("athleteId") String athleteId);

	// Import's counterpart to the two queries above (PR #707 review, finding 3): scoped to the
	// activities one import run created, read after its deferred-link pass so a freshly marked
	// duplicate is already excluded (it contributes nothing to gear totals). Same per-activity
	// gear-time rule and #690's UTC date column - the import builds both its bike totals and
	// its component window backfills from these rows. Distance included: unlike the bike
	// counters (whose km arrives lifetime-summed from the export), a fresh component's totals
	// are built from the window, km included.
	// Native, with the ids bound as ONE Postgres array (= any), not JPQL "in :ids": Hibernate
	// expands a collection parameter into one bind per element, and the wire protocol counts a
	// statement's binds in 16 bits, so a large enough import would fail outright.
	@Query(value = "select bike_id, (start_date at time zone 'UTC')::date, distance_km, "
			+ "case when moving_time > 0 then moving_time else coalesce(elapsed_seconds, 0) end "
			+ "from activity where id = any(cast(:ids as varchar[])) and bike_id is not null "
			+ "and primary_activity_id is null", nativeQuery = true)
	List<Object[]> findVisibleBikeGearRowsByIds(@Param("ids") String[] ids);

	// Issue #503 (phase 2): RunningPowerSourceRecomputeService's candidate pool - every run whose
	// resolved power source no longer matches the athlete's *current* preference. powerSource is
	// only ever set for FIT-sourced runs (see ParseFileTasklet), so this never matches a non-FIT
	// or non-run activity.
	@Query("select a from Activity a where a.athlete.id = :athleteId and a.sport = com.cadence.api.common.domain.Sport.RUN "
			+ "and a.powerSource is not null and a.powerSource <> :preference")
	List<Activity> findRunningPowerSourceMismatches(@Param("athleteId") String athleteId,
			@Param("preference") com.cadence.api.athletes.RunningPowerSource preference);
}
