package com.cadence.api.export;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.BestEffort;
import com.cadence.api.activities.BestEffortRepository;
import com.cadence.api.activities.LapMapper;
import com.cadence.api.activities.LapRepository;
import com.cadence.api.activities.StreamService;
import com.cadence.api.activities.dto.LapResponse;
import com.cadence.api.athletes.ExcludedThresholdCandidate;
import com.cadence.api.athletes.ExcludedThresholdCandidateRepository;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ZoneSetRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.courses.Course;
import com.cadence.api.courses.CourseRepository;
import com.cadence.api.courses.CourseService;
import com.cadence.api.export.dto.ActivityExportEntry;
import com.cadence.api.export.dto.BestEffortExportEntry;
import com.cadence.api.export.dto.ExportCounts;
import com.cadence.api.export.dto.ProfileExportEntry;
import com.cadence.api.export.dto.ThresholdHistoryExportEntry;
import com.cadence.api.export.dto.ZoneSetExportEntry;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.gear.ComponentRepository;
import com.cadence.api.gear.GearMapper;
import com.cadence.api.gear.GearService;
import com.cadence.api.gear.ShoeRepository;
import com.cadence.api.gear.ShoeService;
import com.cadence.api.gear.dto.BikeResponse;
import com.cadence.api.gear.dto.ComponentResponse;
import com.cadence.api.gear.dto.ShoeResponse;
import com.cadence.api.races.RaceCommentRepository;
import com.cadence.api.races.RaceRepository;
import com.cadence.api.races.RaceService;
import com.cadence.api.scheduling.ScheduledWorkoutRepository;
import com.cadence.api.scheduling.SchedulingMapper;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.workouts.Workout;
import com.cadence.api.workouts.WorkoutMapper;
import com.cadence.api.workouts.WorkoutRepository;
import com.cadence.api.workouts.WorkoutTagRepository;
import com.cadence.api.workouts.dto.WorkoutDetailResponse;
import jakarta.persistence.EntityManager;
import java.time.Instant;
import java.util.List;
import java.util.function.Consumer;
import java.util.function.IntConsumer;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.core.JsonGenerator;

/**
 * Streams one athlete's full data export straight into the given generator, one section/record
 * at a time, so peak memory stays bounded to a single activity's laps+streams rather than the
 * athlete's whole history. Read-only and transactional so lazy associations (e.g. Shoe's model/
 * version, walked by ShoeService.toResponse) stay resolvable for the whole call - open-in-view is
 * off, so without this boundary those would throw once touched outside a session.
 *
 * <p>{@code entityManager.clear()} after every activity is load-bearing, not cosmetic: Hibernate's
 * persistence context pins every entity it loads for the life of the transaction, so without this
 * a large account (thousands of activities, millions of {@code Record} rows) fills the identity
 * map and OOMs well before the JSON/gzip side of this class ever sees that much data. Detaching
 * per-activity is safe because every field touched on an already-processed (or not-yet-processed)
 * Activity afterward is either a plain column or a lazy association read via {@code .getId()} only
 * (see ActivityService.toResponse / SchedulingMapper), which Hibernate resolves off the proxy
 * itself without needing the owning session.
 */
@Component
public class ExportWriter {

	// Persisting after every single item would mean one DB write per row in a multi-thousand-
	// activity export - throttle to every 20 items (still gives a smooth-looking bar).
	private static final int PROGRESS_INTERVAL = 20;

	/** Wraps an onProgress callback with throttling. {@link #flush()} bypasses the throttle -
	 * called at section boundaries so the persisted count never drifts far behind reality
	 * (otherwise a section with, say, 7 items never fires at all, since 7 % 20 != 0). */
	private static final class Progress {
		private final IntConsumer onProgress;
		private int count;

		Progress(IntConsumer onProgress) {
			this.onProgress = onProgress;
		}

		void tick() {
			count++;
			if (count % PROGRESS_INTERVAL == 0) {
				onProgress.accept(count);
			}
		}

		void tick(int n) {
			for (int i = 0; i < n; i++) {
				tick();
			}
		}

		void flush() {
			onProgress.accept(count);
		}
	}

	private final ActivityRepository activityRepository;
	private final ActivityService activityService;
	private final LapRepository lapRepository;
	private final LapMapper lapMapper;
	private final StreamService streamService;
	private final CourseRepository courseRepository;
	private final CourseService courseService;
	private final RaceRepository raceRepository;
	private final RaceService raceService;
	private final RaceCommentRepository raceCommentRepository;
	private final WorkoutRepository workoutRepository;
	private final WorkoutMapper workoutMapper;
	private final WorkoutTagRepository workoutTagRepository;
	private final ScheduledWorkoutRepository scheduledWorkoutRepository;
	private final SchedulingMapper schedulingMapper;
	private final GearService gearService;
	private final ShoeService shoeService;
	private final BikeRepository bikeRepository;
	private final ShoeRepository shoeRepository;
	private final ComponentRepository componentRepository;
	private final GearMapper gearMapper;
	private final ThresholdHistoryRepository thresholdHistoryRepository;
	private final BestEffortRepository bestEffortRepository;
	private final ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository;
	private final UserRepository userRepository;
	private final ZoneSetRepository zoneSetRepository;
	private final EntityManager entityManager;

	// A field maps to exactly one sport - ftp -> bike, the other two -> run - same mapping
	// ThresholdHistoryCalculator.sportFor uses (duplicated rather than shared: that one's
	// private, and this is a small enough mapping that a local copy matches this codebase's own
	// established convention over reaching into another class's implementation detail).
	private static final java.util.Map<Sport, java.util.List<ThresholdField>> THRESHOLD_FIELDS_FOR_SPORT = java.util.Map.of(
			Sport.BIKE, java.util.List.of(ThresholdField.FTP),
			Sport.RUN, java.util.List.of(ThresholdField.CRITICAL_RUN_POWER, ThresholdField.THRESHOLD_PACE));

	public ExportWriter(ActivityRepository activityRepository, ActivityService activityService, LapRepository lapRepository,
			LapMapper lapMapper, StreamService streamService, CourseRepository courseRepository, CourseService courseService,
			RaceRepository raceRepository, RaceService raceService, RaceCommentRepository raceCommentRepository,
			WorkoutRepository workoutRepository, WorkoutMapper workoutMapper, WorkoutTagRepository workoutTagRepository,
			ScheduledWorkoutRepository scheduledWorkoutRepository, SchedulingMapper schedulingMapper,
			GearService gearService, ShoeService shoeService, BikeRepository bikeRepository, ShoeRepository shoeRepository,
			ComponentRepository componentRepository, GearMapper gearMapper,
			ThresholdHistoryRepository thresholdHistoryRepository, BestEffortRepository bestEffortRepository,
			UserRepository userRepository, ZoneSetRepository zoneSetRepository, EntityManager entityManager,
			ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository) {
		this.activityRepository = activityRepository;
		this.activityService = activityService;
		this.lapRepository = lapRepository;
		this.lapMapper = lapMapper;
		this.streamService = streamService;
		this.courseRepository = courseRepository;
		this.courseService = courseService;
		this.raceRepository = raceRepository;
		this.raceService = raceService;
		this.raceCommentRepository = raceCommentRepository;
		this.workoutRepository = workoutRepository;
		this.workoutMapper = workoutMapper;
		this.workoutTagRepository = workoutTagRepository;
		this.scheduledWorkoutRepository = scheduledWorkoutRepository;
		this.schedulingMapper = schedulingMapper;
		this.gearService = gearService;
		this.shoeService = shoeService;
		this.bikeRepository = bikeRepository;
		this.shoeRepository = shoeRepository;
		this.componentRepository = componentRepository;
		this.gearMapper = gearMapper;
		this.thresholdHistoryRepository = thresholdHistoryRepository;
		this.bestEffortRepository = bestEffortRepository;
		this.excludedThresholdCandidateRepository = excludedThresholdCandidateRepository;
		this.userRepository = userRepository;
		this.zoneSetRepository = zoneSetRepository;
		this.entityManager = entityManager;
	}

	private static java.util.List<ThresholdField> thresholdFieldsFor(Sport sportFilter) {
		return sportFilter == null
				? java.util.List.of(ThresholdField.values())
				: THRESHOLD_FIELDS_FOR_SPORT.getOrDefault(sportFilter, java.util.List.of());
	}

	/** {@code sportFilter} narrows activities/races/workouts/scheduled_workouts to one discipline;
	 * {@code null} exports everything, unchanged from before this filter existed. Equipment is
	 * always exported in full either way - it's small, and shoes have no sport of their own to
	 * filter by.
	 *
	 * <p>Annotated independently rather than just delegating to the 4-arg overload below: a
	 * same-class call to that overload wouldn't go through this bean's transactional proxy
	 * (Spring AOP self-invocation), silently dropping {@code @Transactional} and breaking every
	 * lazy association this class relies on being resolvable - caught by
	 * ExportWriterIntegrationTest failing with LazyInitializationException the first time this
	 * was missed. */
	@Transactional(readOnly = true)
	public void write(String athleteId, Sport sportFilter, JsonGenerator generator) {
		write(athleteId, sportFilter, false, generator, step -> { });
	}

	/** As {@link #write(String, Sport, JsonGenerator)}, but calls {@code onStep} with one of
	 * "equipment"/"workouts"/"activities"/"races"/"scheduled_workouts" right as each section
	 * starts - what a progress dialog polls ExportJob.currentStep for. {@code onStep} is expected
	 * to persist independently of this method's own transaction (see ExportProgressUpdater) - it
	 * must not be assumed to see the writes this transaction hasn't committed yet, or vice versa. */
	@Transactional(readOnly = true)
	public void write(String athleteId, Sport sportFilter, JsonGenerator generator, Consumer<String> onStep) {
		write(athleteId, sportFilter, false, generator, onStep);
	}

	/** As {@link #write(String, Sport, JsonGenerator, Consumer)}, but also turns onStep's coarse
	 * per-section signal into a fine-grained item-level progress bar *scoped to the current
	 * section* (see the includeProfile overload below for what onTotal/onProgress mean). */
	@Transactional(readOnly = true)
	public void write(String athleteId, Sport sportFilter, JsonGenerator generator, Consumer<String> onStep,
			IntConsumer onTotal, IntConsumer onProgress) {
		write(athleteId, sportFilter, false, generator, onStep, onTotal, onProgress);
	}

	/** As {@link #write(String, Sport, JsonGenerator)}, but with {@code includeProfile} - see the
	 * 7-arg overload below for what it adds. */
	@Transactional(readOnly = true)
	public void write(String athleteId, Sport sportFilter, boolean includeProfile, JsonGenerator generator,
			Consumer<String> onStep) {
		write(athleteId, sportFilter, includeProfile, generator, onStep, total -> { }, processed -> { });
	}

	/** As {@link #write(String, Sport, boolean, JsonGenerator, Consumer)}, but also turns onStep's
	 * coarse per-section signal into a fine-grained item-level progress bar *scoped to the
	 * current section* - e.g. while onStep is "activities", onTotal/onProgress report activities
	 * specifically, not a blend across every kind of data. {@code onTotal} fires once per
	 * section, right after onStep, with that section's own count from computeCounts (the same
	 * cheap count queries the "counts" file field already computes - so this is free, no second
	 * query); {@code onProgress} fires with a running count *reset to 0 at the start of each
	 * section* as each item in it is written, throttled (see Progress) so a multi-thousand-row
	 * export doesn't turn into a DB write per row. "equipment" covers bikes+shoes+components
	 * combined (one section/one onStep call), so its total is the sum of those three. Same
	 * persist-independently contract as onStep.
	 *
	 * <p>{@code includeProfile} adds two more top-level sections - "profile" (the athlete's own
	 * live age/weight/ftp/criticalRunPower/thresholdPace/lthr/maxHr/restingHr) and "zones"
	 * (whatever ZoneSet rows exist) - omitted entirely (not written as null) when false, the
	 * default. Opt-in because, unlike every other section here, these are the *importing*
	 * athlete's own account settings, not portable training-history data - see ImportReader's
	 * importProfile/importZones for why silently overwriting them on every import would be
	 * wrong. No onStep/progress of its own - at most 8 scalar fields + 4 zone-set rows, not
	 * worth a progress bar. */
	@Transactional(readOnly = true)
	public void write(String athleteId, Sport sportFilter, boolean includeProfile, JsonGenerator generator,
			Consumer<String> onStep, IntConsumer onTotal, IntConsumer onProgress) {
		generator.writeStartObject();
		generator.writeStringProperty("generated_at", Instant.now().toString());
		generator.writeStringProperty("athlete_id", athleteId);
		ExportCounts counts = computeCounts(athleteId, sportFilter);
		generator.writePOJOProperty("counts", counts);

		// Equipment and workouts come before activities (which reference bike/shoe/workout ids),
		// and activities come before races/scheduled_workouts (which reference activity ids) -
		// dependency order, so a forward-only streaming importer can resolve id references in one
		// pass without having to look ahead. See ImportReader for the reader side of this contract.
		Progress progress = startSection(onStep, onTotal, onProgress, "equipment",
				(int) (counts.bikes() + counts.shoes() + counts.components()));
		writeEquipment(athleteId, generator, progress);
		progress.flush();

		progress = startSection(onStep, onTotal, onProgress, "workouts", (int) counts.workouts());
		writeWorkouts(athleteId, sportFilter, generator, progress);
		progress.flush();

		progress = startSection(onStep, onTotal, onProgress, "activities", (int) counts.activities());
		writeActivities(athleteId, sportFilter, generator, progress);
		progress.flush();

		progress = startSection(onStep, onTotal, onProgress, "courses", (int) counts.courses());
		writeCourses(athleteId, generator, progress);
		progress.flush();

		progress = startSection(onStep, onTotal, onProgress, "races", (int) counts.races());
		writeRaces(athleteId, sportFilter, generator, progress);
		progress.flush();
		writeRaceComments(athleteId, generator);

		progress = startSection(onStep, onTotal, onProgress, "scheduled_workouts", (int) counts.scheduledWorkouts());
		writeScheduledWorkouts(athleteId, sportFilter, generator, progress);
		progress.flush();

		progress = startSection(onStep, onTotal, onProgress, "threshold_history", (int) counts.thresholdHistory());
		writeThresholdHistory(athleteId, sportFilter, generator, progress);
		progress.flush();
		writeThresholdExclusions(athleteId, sportFilter, generator);

		progress = startSection(onStep, onTotal, onProgress, "best_efforts", (int) counts.bestEfforts());
		writeBestEfforts(athleteId, sportFilter, generator, progress);
		progress.flush();

		if (includeProfile) {
			User athlete = userRepository.findById(athleteId).orElseThrow();
			// thresholdPace defaults to "" (never null) on the entity, same as Django's model -
			// normalized to null here so an athlete with no value set round-trips the same way
			// every other unset field in this section does (and matches export_writer.py's
			// _write_profile exactly, so a file this backend writes imports identically either way).
			String thresholdPace = athlete.getThresholdPace() == null || athlete.getThresholdPace().isBlank()
					? null : athlete.getThresholdPace();
			generator.writePOJOProperty("profile", new ProfileExportEntry(athlete.getAge(), athlete.getWeightKg(),
					athlete.getFtp(), athlete.getCriticalRunPower(), thresholdPace, athlete.getLthr(),
					athlete.getMaxHr(), athlete.getRestingHr()));
			generator.writePOJOProperty("zones", zoneSetRepository.findByAthleteId(athleteId).stream()
					.map(zs -> new ZoneSetExportEntry(zs.getType(), zs.getZones()))
					.toList());
		}

		generator.writeEndObject();
	}

	private static Progress startSection(
			Consumer<String> onStep, IntConsumer onTotal, IntConsumer onProgress, String step, int total) {
		onStep.accept(step);
		onTotal.accept(total);
		return new Progress(onProgress);
	}

	/** Cheap upfront count queries (no row materialization) for the "counts" metadata block at
	 * the top of the file - the same filtered scope each writeX method below uses. */
	private ExportCounts computeCounts(String athleteId, Sport sportFilter) {
		long activities = sportFilter == null ? activityRepository.countByAthleteId(athleteId)
				: activityRepository.countByAthleteIdAndSport(athleteId, sportFilter);
		long races = sportFilter == null ? raceRepository.countByAthleteId(athleteId)
				: raceRepository.countByAthleteIdAndEffectiveSport(athleteId, sportFilter);
		long workouts = sportFilter == null ? workoutRepository.countByCreatedById(athleteId)
				: workoutRepository.countByCreatedByIdAndSport(athleteId, sportFilter);
		long scheduledWorkouts = sportFilter == null ? scheduledWorkoutRepository.countByAthleteId(athleteId)
				: scheduledWorkoutRepository.countByAthleteIdAndWorkoutSport(athleteId, sportFilter);
		long thresholdHistory = sportFilter == null
				? thresholdHistoryRepository.countByAthleteId(athleteId)
				: thresholdHistoryRepository.countByAthleteIdAndFieldIn(athleteId, thresholdFieldsFor(sportFilter));
		long bestEfforts = sportFilter == null
				? bestEffortRepository.countByAthleteId(athleteId)
				: bestEffortRepository.countByAthleteIdAndActivitySport(athleteId, sportFilter);
		// Courses and equipment are always exported in full, regardless of the sport filter -
		// courses have no sport of their own (a course could in principle be raced by more than
		// one sport), equipment is small and shoes have no sport of their own either.
		long courses = courseRepository.countByAthleteId(athleteId);
		long raceComments = raceCommentRepository.countByRaceAthleteId(athleteId);
		return new ExportCounts(activities, courses, races, raceComments, workouts, scheduledWorkouts, thresholdHistory,
				bestEfforts, bikeRepository.countByAthleteId(athleteId), shoeRepository.countByAthleteIdAndRetiredFalse(athleteId),
				componentRepository.countByAthleteId(athleteId));
	}

	private void writeActivities(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		// A multisport parent's own sport is MULTISPORT, not e.g. BIKE, so filtering by sport here
		// naturally excludes multisport parents while still including any matching individual legs -
		// no special-case code needed. A leg whose parent got excluded this way just carries a
		// parent_activity_id ImportReader won't find in this file; its deferred-link resolution
		// already handles that (skips the link rather than failing).
		List<Activity> activities = sportFilter == null
				? activityRepository.findByAthleteIdOrderByStartDate(athleteId)
				: activityRepository.findByAthleteIdAndSportOrderByStartDate(athleteId, sportFilter);

		generator.writeArrayPropertyStart("activities");
		for (Activity activity : activities) {
			List<LapResponse> laps = lapRepository.findByActivityIdOrderByIndex(activity.getId()).stream()
					.map(lapMapper::toResponse)
					.toList();
			// "high" resolution == no downsampling (StreamService.getStreams step=1 default) - a
			// full data export shouldn't quietly thin out the athlete's own recorded data.
			generator.writePOJO(new ActivityExportEntry(
					activityService.toResponse(activity).withoutTransientThresholdState(), laps,
					streamService.getStreams(activity, null, "high")));
			entityManager.clear();
			progress.tick();
		}
		generator.writeEndArray();
	}

	private void writeCourses(String athleteId, JsonGenerator generator, Progress progress) {
		generator.writeArrayPropertyStart("courses");
		for (Course course : courseRepository.findByAthleteId(athleteId)) {
			generator.writePOJO(courseService.toExportEntry(course));
			progress.tick();
		}
		generator.writeEndArray();
	}

	private void writeRaceComments(String athleteId, JsonGenerator generator) {
		// Written inside the "races" step (no separate onStep/progress total of its own) - a
		// race's handful of comments isn't worth a dedicated progress-bar section.
		generator.writeArrayPropertyStart("race_comments");
		for (var comment : raceCommentRepository.findByRaceAthleteIdOrderByCreatedAt(athleteId)) {
			String parentId = comment.getParent() != null ? comment.getParent().getId() : null;
			generator.writePOJO(new com.cadence.api.export.dto.RaceCommentExportEntry(
					comment.getId(), comment.getRace().getId(), comment.getRole().wireValue(), comment.getText(),
					comment.getWeek(), parentId, comment.getCreatedAt()));
		}
		generator.writeEndArray();
	}

	private void writeRaces(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		generator.writeArrayPropertyStart("races");
		for (var race : raceRepository.findByAthleteIdOrderByDateAsc(athleteId)) {
			// A race's own sport can be null even when it's linked to an activity - linking to
			// an *existing* race (as opposed to "mark this activity as a race", which sets sport
			// at creation) never backfills it. Fall back to the linked activity's sport so a
			// sport-scoped export doesn't silently drop these. A race with no sport recorded and
			// no linked activity to infer one from is still excluded under a filter - ambiguous
			// otherwise.
			Sport effectiveSport = race.getSport() != null ? race.getSport()
					: race.getActivity() != null ? race.getActivity().getSport() : null;
			if (sportFilter == null || sportFilter.equals(effectiveSport)) {
				generator.writePOJO(raceService.toResponse(race));
				progress.tick();
			}
		}
		generator.writeEndArray();
	}

	private void writeWorkouts(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		generator.writeArrayPropertyStart("workouts");
		for (Workout workout : workoutRepository.findByCreatedByIdOrderByIdDesc(athleteId)) {
			if (sportFilter == null || sportFilter.equals(workout.getSport())) {
				List<String> tags = workoutTagRepository.findTagNamesByWorkoutId(workout.getId());
				generator.writePOJO(new WorkoutDetailResponse(
						workoutMapper.toResponse(workout, tags), workoutMapper.toStepTree(workout.getSteps())));
				progress.tick();
			}
		}
		generator.writeEndArray();
	}

	private void writeScheduledWorkouts(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		generator.writeArrayPropertyStart("scheduled_workouts");
		for (var scheduled : scheduledWorkoutRepository.findByAthleteIdOrderByDate(athleteId)) {
			if (sportFilter == null || sportFilter.equals(scheduled.getWorkout().getSport())) {
				generator.writePOJO(schedulingMapper.toResponse(scheduled));
				progress.tick();
			}
		}
		generator.writeEndArray();
	}

	private void writeThresholdHistory(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		List<ThresholdHistory> entries = sportFilter == null
				? thresholdHistoryRepository.findByAthleteIdOrderByEffectiveFrom(athleteId)
				: thresholdHistoryRepository.findByAthleteIdAndFieldInOrderByEffectiveFrom(athleteId, thresholdFieldsFor(sportFilter));
		generator.writeArrayPropertyStart("threshold_history");
		for (ThresholdHistory entry : entries) {
			// getSourceActivity() is null for a manually-entered value (see
			// ThresholdHistoryService.recordManualValue) - not sourced from any activity.
			String sourceActivityId = entry.getSourceActivity() != null ? entry.getSourceActivity().getId() : null;
			generator.writePOJO(new ThresholdHistoryExportEntry(entry.getField(), entry.getValueNumeric(),
					entry.getValuePace(), sourceActivityId, entry.getEffectiveFrom(), entry.getCurrentFrom(), entry.getKind()));
			progress.tick();
		}
		generator.writeEndArray();
	}

	// Issue #616: the activities the athlete excluded from threshold detection, per field. Without
	// these an import would bring a known-bad anchor back the next time the ledger is rebuilt.
	// Filtered on the activity's own sport, like writeBestEfforts, so a sport-scoped export never
	// names an activity it doesn't contain. Written inside the "threshold_history" step (no
	// onStep/progress of its own), like race_comments inside "races" - an athlete has a handful.
	private void writeThresholdExclusions(String athleteId, Sport sportFilter, JsonGenerator generator) {
		generator.writeArrayPropertyStart("threshold_exclusions");
		List<ExcludedThresholdCandidate> entries = sportFilter == null
				? excludedThresholdCandidateRepository.findByAthleteIdOrderByFieldAscActivityIdAsc(athleteId)
				: excludedThresholdCandidateRepository.findByAthleteIdAndActivitySportOrderByFieldAscActivityIdAsc(
						athleteId, sportFilter);
		for (ExcludedThresholdCandidate entry : entries) {
			generator.writePOJO(new com.cadence.api.export.dto.ThresholdExclusionExportEntry(
					entry.getField().wireValue(), entry.getActivity().getId()));
		}
		generator.writeEndArray();
	}

	// Carries over the athlete's own already-computed, already-capped (per bestEffortTopN)
	// best-effort rows verbatim - ImportReader#importBestEfforts bulk-inserts these with the
	// activityId remapped, same as writeThresholdHistory/importThresholdHistory, so a straight
	// export/import round trip needs no post-import recompute to show a populated Best Efforts /
	// Top Efforts screen.
	private void writeBestEfforts(String athleteId, Sport sportFilter, JsonGenerator generator, Progress progress) {
		List<BestEffort> entries = sportFilter == null
				? bestEffortRepository.findByAthleteId(athleteId)
				: bestEffortRepository.findByAthleteIdAndActivitySportOrderByKindAscWindowAscValueDesc(athleteId, sportFilter);
		generator.writeArrayPropertyStart("best_efforts");
		for (BestEffort entry : entries) {
			generator.writePOJO(new BestEffortExportEntry(entry.getKind(), entry.getWindow(), entry.getValue(),
					entry.getUnit(), entry.getDate(), entry.getActivity().getId()));
			progress.tick();
		}
		generator.writeEndArray();
	}

	private void writeEquipment(String athleteId, JsonGenerator generator, Progress progress) {
		List<Bike> bikes = gearService.listBikes(athleteId);

		generator.writeObjectPropertyStart("equipment");

		List<BikeResponse> bikeResponses = bikes.stream().map(gearService::toBikeResponse).toList();
		generator.writePOJOProperty("bikes", bikeResponses);
		progress.tick(bikeResponses.size());

		// Shoe/Component have no retired flag of their own to filter here; listShoes already
		// excludes retired shoes (findByAthleteIdAndRetiredFalseOrderByIdDesc) - matches the
		// "active gear only" scope for this export.
		List<ShoeResponse> shoeResponses = shoeService.listShoes(athleteId).stream().map(shoeService::toResponse).toList();
		generator.writePOJOProperty("shoes", shoeResponses);
		progress.tick(shoeResponses.size());

		// #690: components are athlete-owned now - every component of the athlete exports,
		// fitted or not, each with its full installation history (which bike it was on when).
		// The old chain skipped un-fitted parts by walking bikes.
		List<ComponentResponse> componentResponses = gearService.listComponentResponsesForAthlete(athleteId);
		generator.writePOJOProperty("components", componentResponses);
		progress.tick(componentResponses.size());

		generator.writeEndObject();
	}
}
