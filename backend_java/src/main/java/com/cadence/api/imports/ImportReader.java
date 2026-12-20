package com.cadence.api.imports;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.BestEffort;
import com.cadence.api.activities.BestEffortRepository;
import com.cadence.api.activities.Lap;
import com.cadence.api.activities.LapRepository;
import com.cadence.api.activities.TagService;
import com.cadence.api.activities.dto.ActivityResponse;
import com.cadence.api.activities.dto.LapResponse;
import com.cadence.api.activities.dto.StreamsResponse;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ZoneSet;
import com.cadence.api.athletes.ZoneSetRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.export.dto.ActivityExportEntry;
import com.cadence.api.export.dto.BestEffortExportEntry;
import com.cadence.api.export.dto.ExportCounts;
import com.cadence.api.export.dto.ProfileExportEntry;
import com.cadence.api.export.dto.ThresholdHistoryExportEntry;
import com.cadence.api.export.dto.ZoneSetExportEntry;
import com.cadence.api.gear.Bike;
// The entity is spelled fully qualified in this file - `Component` alone would clash with the
// org.springframework.stereotype.Component import below.
import com.cadence.api.gear.ComponentRepository;
import com.cadence.api.gear.GearMileageService;
import com.cadence.api.gear.GearService;
import com.cadence.api.gear.Shoe;
import com.cadence.api.gear.ShoeModel;
import com.cadence.api.gear.ShoeModelRepository;
import com.cadence.api.gear.ShoeModelVersion;
import com.cadence.api.gear.ShoeModelVersionRepository;
import com.cadence.api.gear.ShoeService;
import com.cadence.api.gear.dto.BikeCreateRequest;
import com.cadence.api.gear.dto.BikeResponse;
import com.cadence.api.gear.dto.ShoeCreateRequest;
import com.cadence.api.gear.dto.ShoeResponse;
import com.cadence.api.imports.dto.ImportCounts;
import com.cadence.api.races.Race;
import com.cadence.api.races.RaceComment;
import com.cadence.api.races.RaceCommentRepository;
import com.cadence.api.races.RaceCommentRole;
import com.cadence.api.races.RaceService;
import com.cadence.api.races.dto.RaceCreateRequest;
import com.cadence.api.races.dto.RaceResponse;
import com.cadence.api.scheduling.ScheduledWorkout;
import com.cadence.api.scheduling.SchedulingService;
import com.cadence.api.scheduling.dto.ScheduledWorkoutResponse;
import com.cadence.api.uploads.batch.RecordRow;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.workouts.Workout;
import com.cadence.api.workouts.WorkoutService;
import com.cadence.api.workouts.dto.WorkoutCreateRequest;
import com.cadence.api.workouts.dto.WorkoutDetailResponse;
import java.io.BufferedInputStream;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Timestamp;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Consumer;
import java.util.function.IntConsumer;
import java.util.zip.GZIPInputStream;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.batch.infrastructure.item.Chunk;
import org.springframework.batch.infrastructure.item.database.JdbcBatchItemWriter;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.core.JsonParser;
import tools.jackson.core.JsonToken;
import tools.jackson.databind.json.JsonMapper;

/**
 * Reads one athlete's exported data file back in, creating brand-new rows with fresh ids - except
 * activities, which are deduplicated against the target athlete's existing ones by
 * {@link ActivityDedupKey} (date, sport, distance, moving time) before creating a row, so
 * re-importing an athlete's own already-existing data doesn't silently duplicate every activity.
 * Everything else (races, workouts, gear, ...) keeps the original create-fresh policy - see the
 * plan doc for why.
 *
 * <p>Deliberately not one big {@code @Transactional} method: that's exactly the mistake that
 * OOM'd {@code ExportWriter} on the read side (see its Javadoc) - here on the write side, holding
 * thousands of newly-{@code @Transactional}-managed entities across one long transaction would
 * fail the same way. Every item (bike/shoe/component/workout/activity/race/scheduled workout)
 * commits in its own short transaction via {@link #transactionTemplate} instead, both to bound
 * memory and so one bad item can be skipped without losing everything already imported.
 *
 * <p>{@code Record} rows never become JPA entities at all - {@link #recordItemWriter} is the same
 * raw-SQL bean the upload pipeline uses ({@code UploadJobConfig.recordItemWriter}), reused as-is.
 *
 * <p>Cross-reference remapping: {@code ExportWriter} deliberately emits equipment and workouts
 * before activities, and activities before races/scheduled_workouts, so this single forward
 * streaming pass can resolve old-id -> new-entity references as it goes. The one exception is
 * Activity.parent_activity_id/primary_activity_id, which points at another activity that may
 * appear later in the same array - those are queued into {@link #deferredActivityLinks} and
 * resolved in a final cheap pass once every activity has a new id.
 */
@Component
public class ImportReader {

	private static final Logger log = LoggerFactory.getLogger(ImportReader.class);

	private final GearService gearService;
	private final GearMileageService gearMileageService;
	private final ComponentRepository componentRepository;
	private final ShoeService shoeService;
	private final ShoeModelRepository shoeModelRepository;
	private final ShoeModelVersionRepository shoeModelVersionRepository;
	private final WorkoutService workoutService;
	private final com.cadence.api.courses.CourseService courseService;
	private final RaceService raceService;
	private final RaceCommentRepository raceCommentRepository;
	private final SchedulingService schedulingService;
	private final TagService tagService;
	private final ActivityRepository activityRepository;
	private final BestEffortRepository bestEffortRepository;
	private final LapRepository lapRepository;
	private final com.cadence.api.activities.ActivityDurabilityRepository activityDurabilityRepository;
	private final JdbcBatchItemWriter<RecordRow> recordItemWriter;
	private final JsonMapper jsonMapper;
	private final UserRepository userRepository;
	private final ThresholdHistoryRepository thresholdHistoryRepository;
	private final ZoneSetRepository zoneSetRepository;
	private final com.cadence.api.athletes.ThresholdSuggestionService thresholdSuggestionService;
	private final TransactionTemplate transactionTemplate;
	private final com.cadence.api.athletes.ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository;

	public ImportReader(GearService gearService, ShoeService shoeService, ShoeModelRepository shoeModelRepository,
			ShoeModelVersionRepository shoeModelVersionRepository, WorkoutService workoutService,
			com.cadence.api.courses.CourseService courseService, RaceService raceService,
			RaceCommentRepository raceCommentRepository, SchedulingService schedulingService, TagService tagService,
			ActivityRepository activityRepository, BestEffortRepository bestEffortRepository,
			LapRepository lapRepository, com.cadence.api.activities.ActivityDurabilityRepository activityDurabilityRepository,
			JdbcBatchItemWriter<RecordRow> recordItemWriter, JsonMapper jsonMapper,
			UserRepository userRepository, ThresholdHistoryRepository thresholdHistoryRepository,
			ZoneSetRepository zoneSetRepository,
			com.cadence.api.athletes.ThresholdSuggestionService thresholdSuggestionService,
			PlatformTransactionManager transactionManager,
			com.cadence.api.athletes.ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository,
			GearMileageService gearMileageService, ComponentRepository componentRepository) {
		this.gearService = gearService;
		this.shoeService = shoeService;
		this.shoeModelRepository = shoeModelRepository;
		this.shoeModelVersionRepository = shoeModelVersionRepository;
		this.workoutService = workoutService;
		this.courseService = courseService;
		this.raceService = raceService;
		this.raceCommentRepository = raceCommentRepository;
		this.schedulingService = schedulingService;
		this.tagService = tagService;
		this.activityRepository = activityRepository;
		this.bestEffortRepository = bestEffortRepository;
		this.lapRepository = lapRepository;
		this.activityDurabilityRepository = activityDurabilityRepository;
		this.recordItemWriter = recordItemWriter;
		this.jsonMapper = jsonMapper;
		this.userRepository = userRepository;
		this.thresholdHistoryRepository = thresholdHistoryRepository;
		this.zoneSetRepository = zoneSetRepository;
		this.thresholdSuggestionService = thresholdSuggestionService;
		this.transactionTemplate = new TransactionTemplate(transactionManager);
		this.excludedThresholdCandidateRepository = excludedThresholdCandidateRepository;
		this.gearMileageService = gearMileageService;
		this.componentRepository = componentRepository;
	}

	private record DeferredActivityLink(String newChildId, String oldTargetId, boolean isParent) {
	}

	// Deliberately not `name`: a matched activity gets renamed from its device-default name to
	// the workout's name (see uploads' matching step), so the export and the athlete's current
	// copy can legitimately have different names for the same real activity.
	private record ActivityDedupKey(LocalDate date, Sport sport, double distanceKm, int movingTime) {
		static ActivityDedupKey of(Activity activity) {
			return new ActivityDedupKey(
					activity.getStartDate().atZone(ZoneOffset.UTC).toLocalDate(), activity.getSport(),
					activity.getDistanceKm(), activity.getMovingTime());
		}

		static ActivityDedupKey of(ActivityResponse ar) {
			return new ActivityDedupKey(
					ar.startDate().atZone(ZoneOffset.UTC).toLocalDate(), ar.sport(), ar.distanceKm(), ar.movingTime());
		}
	}

	private static final class Counts {
		int activities;
		int courses;
		int races;
		int raceComments;
		int workouts;
		int scheduledWorkouts;
		int thresholdHistory;
		int bestEfforts;
		int bikes;
		int shoes;
		int components;
		int skipped;
	}

	// Persisting after every single item would mean one DB write per row in a multi-thousand-
	// activity import - throttle to every 20 items (still gives a smooth-looking bar).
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

		void flush() {
			onProgress.accept(count);
		}
	}

	public ImportCounts read(String athleteId, Path file) throws IOException {
		return read(athleteId, file, step -> { }, total -> { }, processed -> { });
	}

	/** As {@link #read(String, Path)}, but calls {@code onStep} with one of "equipment"/
	 * "workouts"/"activities"/"races"/"scheduled_workouts" right as each section starts - what a
	 * progress dialog polls ImportJob.currentStep for. */
	public ImportCounts read(String athleteId, Path file, Consumer<String> onStep) throws IOException {
		return read(athleteId, file, onStep, total -> { }, processed -> { });
	}

	/** As {@link #read(String, Path, Consumer)}, but also turns onStep's coarse per-section signal
	 * into a fine-grained item-level progress bar *scoped to the current section* - e.g. while
	 * onStep is "activities", onTotal/onProgress report activities specifically, not a blend
	 * across every kind of data. {@code onTotal} fires once per section, right after onStep, by
	 * reading that section's own count from the source file's own "counts" metadata block (see
	 * ExportWriter.computeCounts) - a file exported before that field existed has no "counts"
	 * key, in which case onTotal is simply never called. {@code onProgress} fires with a running
	 * count *reset to 0 at the start of each section* as each item in it is processed (imported
	 * or skipped - either way the reader has moved past it), throttled (see Progress).
	 * "equipment" covers bikes+shoes+components combined (one section/one onStep call), so its
	 * total is the sum of those three. Unlike ExportWriter, neither callback here needs its own
	 * REQUIRES_NEW transaction to be visible to a polling request - this method isn't itself
	 * wrapped in one long transaction (see the class Javadoc: it opens many independent short
	 * ones via transactionTemplate), so a plain save commits on its own already. */
	public ImportCounts read(String athleteId, Path file, Consumer<String> onStep, IntConsumer onTotal,
			IntConsumer onProgress) throws IOException {
		// A fully-loaded, detached entity - not a lazy getReferenceById proxy, which would throw
		// LazyInitializationException the moment anything reads a field off it (as opposed to
		// just passing it along as an FK reference) from outside the specific session that
		// created it, e.g. buildActivity's athlete.getFtp()/etc. below, called from inside a
		// *different*, later transactionTemplate.execute() block than this line runs in. Once
		// loaded, its own columns are safe to read from anywhere - no session needed for that,
		// only for lazy associations (which this class never touches on `athlete`).
		User athlete = userRepository.findById(athleteId).orElseThrow();
		Counts counts = new Counts();
		Map<String, Bike> bikesByOldId = new HashMap<>();
		Map<String, Shoe> shoesByOldId = new HashMap<>();
		Map<String, Workout> workoutsByOldId = new HashMap<>();
		Map<String, String> activityIdMap = new HashMap<>();
		Map<String, String> courseIdMap = new HashMap<>();
		Map<String, String> raceIdMap = new HashMap<>();
		List<DeferredActivityLink> deferredLinks = new ArrayList<>();
		// Ids of activities this run creates (not dedup-matched existing ones) - see
		// addImportedGearTotals after resolveDeferredLinks below.
		List<String> newActivityIds = new ArrayList<>();
		// Components this run creates - the final totals pass backfills their counters from the
		// rides inside their installation windows (new-shape imports carry windows; old-shape
		// files get their component treated as fitted today, matching #690's migration choice).
		List<com.cadence.api.gear.Component> newComponents = new ArrayList<>();
		// Populated by the "counts" case below, which the writer always emits before any section -
		// null only for a file exported before that field existed.
		ExportCounts fileCounts = null;

		try (JsonParser parser = jsonMapper.createParser(
				new GZIPInputStream(new BufferedInputStream(Files.newInputStream(file))))) {
			parser.nextToken(); // START_OBJECT
			while (parser.nextToken() != JsonToken.END_OBJECT) {
				String field = parser.currentName();
				parser.nextToken();
				switch (field) {
					case "counts" -> fileCounts = parser.readValueAs(ExportCounts.class);
					case "equipment" -> {
						Integer total = fileCounts == null ? null
								: (int) (fileCounts.bikes() + fileCounts.shoes() + fileCounts.components());
						Progress progress = startSection(onStep, onTotal, onProgress, "equipment", total);
						importEquipment(parser, athlete, bikesByOldId, shoesByOldId, counts, progress, newComponents);
						progress.flush();
					}
					case "workouts" -> {
						Progress progress = startSection(
								onStep, onTotal, onProgress, "workouts", fileCounts == null ? null : (int) fileCounts.workouts());
						importWorkouts(parser, athlete, workoutsByOldId, counts, progress);
						progress.flush();
					}
					case "activities" -> {
						Progress progress = startSection(onStep, onTotal, onProgress, "activities",
								fileCounts == null ? null : (int) fileCounts.activities());
						importActivities(parser, athlete, workoutsByOldId, bikesByOldId, shoesByOldId, activityIdMap,
								deferredLinks, newActivityIds, counts, progress);
						progress.flush();
					}
					case "courses" -> {
						Progress progress = startSection(
								onStep, onTotal, onProgress, "courses", fileCounts == null ? null : (int) fileCounts.courses());
						importCourses(parser, athlete, activityIdMap, courseIdMap, counts, progress);
						progress.flush();
					}
					case "races" -> {
						Progress progress = startSection(
								onStep, onTotal, onProgress, "races", fileCounts == null ? null : (int) fileCounts.races());
						importRaces(parser, athlete, activityIdMap, courseIdMap, raceIdMap, counts, progress);
						progress.flush();
					}
					case "race_comments" -> importRaceComments(parser, raceIdMap, counts);
					case "scheduled_workouts" -> {
						Progress progress = startSection(onStep, onTotal, onProgress, "scheduled_workouts",
								fileCounts == null ? null : (int) fileCounts.scheduledWorkouts());
						importScheduledWorkouts(parser, athlete, workoutsByOldId, activityIdMap, counts, progress);
						progress.flush();
					}
					case "threshold_history" -> {
						Progress progress = startSection(onStep, onTotal, onProgress, "threshold_history",
								fileCounts == null ? null : (int) fileCounts.thresholdHistory());
						importThresholdHistory(parser, athlete, activityIdMap, counts, progress);
						progress.flush();
						thresholdSuggestionService.invalidate(athlete.getId());
					}
					// Inside the "threshold_history" step - no onStep/progress of its own (see
					// ExportWriter.writeThresholdExclusions). Invalidates the cached suggestions
					// again: an exclusion changes which candidates they offer.
					case "threshold_exclusions" -> {
						importThresholdExclusions(parser, athlete, activityIdMap, counts);
						thresholdSuggestionService.invalidate(athlete.getId());
					}
					case "best_efforts" -> {
						Progress progress = startSection(onStep, onTotal, onProgress, "best_efforts",
								fileCounts == null ? null : (int) fileCounts.bestEfforts());
						importBestEfforts(parser, athlete, activityIdMap, counts, progress);
						progress.flush();
					}
					// No onStep/progress of its own - at most 8 scalar fields + 4 zone-set rows,
					// not worth a progress bar. Present only for a file exported with
					// includeProfile=true (see ExportWriter.write) - absent (not just empty)
					// otherwise, so this is a no-op for every export taken before this feature.
					case "profile" -> importProfile(parser, athlete);
					case "zones" -> importZones(parser, athlete);
					default -> parser.skipChildren(); // generated_at, athlete_id - scalars, nothing to walk
				}
			}
		}

		resolveDeferredLinks(deferredLinks, activityIdMap);
		addImportedGearTotals(athlete, newActivityIds, newComponents);

		return new ImportCounts(counts.activities, counts.courses, counts.races, counts.raceComments, counts.workouts,
				counts.scheduledWorkouts, counts.thresholdHistory, counts.bestEfforts, counts.bikes, counts.shoes,
				counts.components, counts.skipped);
	}

	private static Progress startSection(
			Consumer<String> onStep, IntConsumer onTotal, IntConsumer onProgress, String step, Integer total) {
		onStep.accept(step);
		if (total != null) {
			onTotal.accept(total);
		}
		return new Progress(onProgress);
	}

	private void importEquipment(JsonParser parser, User athlete, Map<String, Bike> bikesByOldId,
			Map<String, Shoe> shoesByOldId, Counts counts, Progress progress, List<com.cadence.api.gear.Component> newComponents) {
		while (parser.nextToken() != JsonToken.END_OBJECT) {
			String field = parser.currentName();
			parser.nextToken();
			switch (field) {
				case "bikes" -> {
					while (parser.nextToken() != JsonToken.END_ARRAY) {
						BikeResponse br = parser.readValueAs(BikeResponse.class);
						try {
							Bike created = transactionTemplate.execute(status -> gearService.createBike(
									athlete, new BikeCreateRequest(br.name(), br.kind(), br.groupset(), br.distanceKm())));
							bikesByOldId.put(br.id(), created);
							counts.bikes++;
						}
						catch (Exception e) {
							counts.skipped++;
							log.warn("Skipped bike import (old id {}): {}", br.id(), e);
						}
						progress.tick();
					}
				}
				case "shoes" -> {
					while (parser.nextToken() != JsonToken.END_ARRAY) {
						ShoeResponse sr = parser.readValueAs(ShoeResponse.class);
						try {
							Shoe created = transactionTemplate.execute(status -> {
								ShoeModelVersion smv = findOrCreateShoeModelVersion(sr.manufacturer(), sr.model(), sr.version());
								// km (accumulated usage) isn't part of ShoeCreateRequest - createShoe always starts a
								// shoe at 0km, same as a brand-new shoe created through the regular UI would.
								return shoeService.createShoe(athlete,
										new ShoeCreateRequest(smv.getId(), sr.colourway(), sr.name(), sr.limitKm(), sr.image()));
							});
							shoesByOldId.put(sr.id(), created);
							counts.shoes++;
						}
						catch (Exception e) {
							// Most commonly a same-name-shoe ConflictException on a re-import - skip, don't abort.
							counts.skipped++;
							log.warn("Skipped shoe import (old id {}): {}", sr.id(), e);
						}
						progress.tick();
					}
				}
				case "components" -> {
					while (parser.nextToken() != JsonToken.END_ARRAY) {
						ComponentImportEntry cr = parser.readValueAs(ComponentImportEntry.class);
						try {
							com.cadence.api.gear.Component created = transactionTemplate.execute(status -> gearService.importComponents(
									athlete, cr, bikesByOldId));
							if (created == null) {
								// Old-shape entry whose bike is not in this file (and wasn't
								// importable before either) - same skip as before #690.
								counts.skipped++;
							}
							else {
								newComponents.add(created);
								counts.components++;
							}
						}
						catch (Exception e) {
							counts.skipped++;
							log.warn("Skipped component import (old id {}): {}", cr.id(), e);
						}
						progress.tick();
					}
				}
				default -> parser.skipChildren();
			}
		}
	}

	private ShoeModelVersion findOrCreateShoeModelVersion(String manufacturer, String model, String version) {
		ShoeModel shoeModel = shoeModelRepository.findFirstByManufacturerAndModel(manufacturer, model)
				.orElseGet(() -> {
					ShoeModel created = new ShoeModel();
					created.setManufacturer(manufacturer);
					created.setModel(model);
					return shoeModelRepository.save(created);
				});
		return shoeModelVersionRepository.findFirstByShoeModelIdAndVersion(shoeModel.getId(), version)
				.orElseGet(() -> {
					ShoeModelVersion created = new ShoeModelVersion();
					created.setShoeModel(shoeModel);
					created.setVersion(version);
					return shoeModelVersionRepository.save(created);
				});
	}

	private void importWorkouts(
			JsonParser parser, User athlete, Map<String, Workout> workoutsByOldId, Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			WorkoutDetailResponse detail = parser.readValueAs(WorkoutDetailResponse.class);
			try {
				// folderId is deliberately null - folders aren't part of the export, and
				// WorkoutService.resolveFolder 404s on an id that doesn't exist for this athlete.
				// duration/tss/chartPreview aren't restored either - createWorkout recomputes them
				// from the step tree, same as the original creation did.
				Workout created = transactionTemplate.execute(status -> workoutService.createWorkout(athlete,
						new WorkoutCreateRequest(detail.workout().name(), detail.workout().sport(), detail.steps(), null,
								detail.workout().tags())));
				workoutsByOldId.put(detail.workout().id(), created);
				counts.workouts++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped workout import (old id {}): {}", detail.workout().id(), e);
			}
			progress.tick();
		}
	}

	private void importActivities(JsonParser parser, User athlete, Map<String, Workout> workoutsByOldId,
			Map<String, Bike> bikesByOldId, Map<String, Shoe> shoesByOldId, Map<String, String> activityIdMap,
			List<DeferredActivityLink> deferredLinks, List<String> newActivityIds, Counts counts, Progress progress) {
		// Preloaded once, not queried per-activity: dedup key -> existing activity id, so a
		// re-import against an athlete who already has this data maps straight to the existing
		// row instead of creating a duplicate (found live: exactly this corrupted a real
		// account's activity history). Updated as new activities are created below too, in case
		// the export itself contains a same-key pair.
		Map<ActivityDedupKey, String> existingByKey = new HashMap<>();
		for (Activity existing : activityRepository.findByAthleteIdOrderByStartDate(athlete.getId())) {
			existingByKey.put(ActivityDedupKey.of(existing), existing.getId());
		}

		while (parser.nextToken() != JsonToken.END_ARRAY) {
			ActivityExportEntry entry = parser.readValueAs(ActivityExportEntry.class);
			try {
				ActivityDedupKey key = ActivityDedupKey.of(entry.activity());
				String existingId = existingByKey.get(key);
				if (existingId != null) {
					// Map the export's old id straight to the existing activity so later entries
					// that reference it (multisport legs, deferred parent/child links) still
					// resolve correctly, instead of silently dropping those links.
					activityIdMap.put(entry.activity().id(), existingId);
					counts.skipped++;
					progress.tick();
					continue;
				}

				String newId = transactionTemplate.execute(status -> {
					Activity activity = buildActivity(entry.activity(), athlete, workoutsByOldId, bikesByOldId, shoesByOldId);
					activity = activityRepository.save(activity);
					// recordItemWriter below is raw JDBC on this same connection/transaction - Hibernate
					// defers the actual INSERT for the row above until flush, so without this the record
					// rows' FK to activity_id fails: the activity doesn't physically exist yet as far as
					// the connection is concerned (found the hard way against a 2600-activity account).
					activityRepository.flush();

					for (LapResponse lap : entry.laps()) {
						Lap l = new Lap();
						l.setActivity(activity);
						l.setIndex(lap.index());
						l.setDuration(lap.duration());
						l.setDistanceKm(lap.distanceKm());
						l.setAvgHr(lap.avgHr());
						l.setAvgPower(lap.avgPower());
						lapRepository.save(l);
					}

					// "durability" is embedded in the activity payload itself (ActivityResponse's
					// own durability field), not a sibling entry key like laps/streams.
					for (var row : entry.activity().durability()) {
						com.cadence.api.activities.ActivityDurability d = new com.cadence.api.activities.ActivityDurability();
						d.setActivity(activity);
						d.setAthlete(athlete);
						d.setSport(activity.getSport());
						d.setBasis(activity.getSport() == Sport.BIKE ? "kj" : "minutes");
						d.setThreshold(row.threshold());
						d.setWindowS(row.windowS());
						d.setPower(row.power());
						d.setStartOffsetS(row.startOffsetS());
						d.setActivityDate(activity.getStartDate().atZone(ZoneOffset.UTC).toLocalDate());
						activityDurabilityRepository.save(d);
					}

					List<RecordRow> rows = buildRecordRows(activity, entry.streams());
					if (!rows.isEmpty()) {
						try {
							recordItemWriter.write(new Chunk<>(rows));
						}
						catch (Exception e) {
							throw new RuntimeException("Failed writing records", e);
						}
					}

					for (String tagName : entry.activity().tags()) {
						tagService.attachTag(activity, athlete, null, tagName);
					}
					return activity.getId();
				});

				activityIdMap.put(entry.activity().id(), newId);
				existingByKey.put(key, newId);
				newActivityIds.add(newId);
				if (entry.activity().parentActivityId() != null) {
					deferredLinks.add(new DeferredActivityLink(newId, entry.activity().parentActivityId(), true));
				}
				if (entry.activity().primaryActivityId() != null) {
					deferredLinks.add(new DeferredActivityLink(newId, entry.activity().primaryActivityId(), false));
				}
				counts.activities++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped activity import (old id {}): {}", entry.activity().id(), e);
			}
			progress.tick();
		}
	}

	private Activity buildActivity(ActivityResponse ar, User athlete, Map<String, Workout> workoutsByOldId,
			Map<String, Bike> bikesByOldId, Map<String, Shoe> shoesByOldId) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(ar.sport());
		activity.setEnvironment(ar.environment());
		activity.setHasGps(ar.hasGps());
		activity.setName(ar.name());
		activity.setStartDate(ar.startDate());
		activity.setSource(ar.source());
		activity.setDevice(ar.device());
		activity.setMovingTime(ar.movingTime());
		// The export format predates elapsed_seconds, so there's nothing better to restore
		// from than movingTime - same fallback as any other ingest path lacking it.
		activity.setElapsedSeconds(ar.movingTime());
		activity.setDistanceKm(ar.distanceKm());
		activity.setDistanceSource(ar.distanceSource());
		activity.setPowerSource(ar.powerSource());
		activity.setAvgPower(ar.avgPower());
		activity.setNormPower(ar.normPower());
		activity.setIntensity(ar.intensity());
		activity.setTss(ar.tss());
		activity.setAvgHr(ar.avgHr());
		activity.setMaxHr(ar.maxHr());
		activity.setAscent(ar.ascent());
		activity.setMaxPower(ar.maxPower());
		activity.setAvgCadence(ar.avgCadence());
		activity.setMaxCadence(ar.maxCadence());
		activity.setMaxSpeed(ar.maxSpeed());
		activity.setTotalDescent(ar.totalDescent());
		activity.setElevationMin(ar.elevationMin());
		activity.setElevationMax(ar.elevationMax());
		activity.setCalories(ar.calories());
		activity.setTrimp(ar.trimp());
		activity.setAvgLeftBalancePct(ar.avgLeftBalancePct());
		activity.setStartWeightKg(ar.startWeightKg());
		activity.setEndWeightKg(ar.endWeightKg());
		activity.setFluidsMl(ar.fluidsMl());
		activity.setAvgAirTemp(ar.avgAirTemp());
		activity.setAvgHumidity(ar.avgHumidity());
		activity.setAvgHeatStrain(ar.avgHeatStrain());
		activity.setMaxHeatStrain(ar.maxHeatStrain());
		activity.setAvgCoreTemp(ar.avgCoreTemp());
		activity.setMaxCoreTemp(ar.maxCoreTemp());
		activity.setAvgSkinTemp(ar.avgSkinTemp());
		activity.setMaxSkinTemp(ar.maxSkinTemp());
		activity.setAerobicTrainingEffect(ar.aerobicTrainingEffect());
		activity.setAnaerobicTrainingEffect(ar.anaerobicTrainingEffect());
		activity.setTrainingEffectLabel(ar.trainingEffectLabel());
		activity.setDecouplingPct(ar.decouplingPct());
		activity.setEfFirst(ar.efFirst());
		activity.setEfSecond(ar.efSecond());
		activity.setSteadySeconds(ar.steadySeconds());
		activity.setDecouplingQualified(ar.decouplingQualified());
		activity.setDecouplingReasons(ar.decouplingReasons() != null ? ar.decouplingReasons() : java.util.List.of());
		activity.setDecouplingVi(ar.decouplingVi());
		activity.setDecouplingIf(ar.decouplingIf());
		activity.setDecouplingAvgTemp(ar.decouplingAvgTemp());
		activity.setDecouplingAvgCore(ar.decouplingAvgCore());
		activity.setDecouplingAvgSkin(ar.decouplingAvgSkin());
		activity.setDecouplingWarm(ar.decouplingWarm());
		activity.setDecouplingHot(ar.decouplingHot());
		activity.setDecouplingHrCoveragePct(ar.decouplingHrCoveragePct());
		activity.setDecouplingPowerCoveragePct(ar.decouplingPowerCoveragePct());
		activity.setDecouplingHalves(ar.decouplingHalves() != null ? ar.decouplingHalves() : java.util.List.of());
		if (ar.workoutId() != null) {
			activity.setWorkout(workoutsByOldId.get(ar.workoutId()));
		}
		if (ar.bikeId() != null) {
			activity.setBike(bikesByOldId.get(ar.bikeId()));
		}
		if (ar.shoeId() != null) {
			activity.setShoe(shoesByOldId.get(ar.shoeId()));
		}
		return activity;
	}

	/**
	 * Reconstructs per-second Record rows from the export's parallel-array stream shape.
	 * Everything except {@code latlng} aligns 1:1 by index with {@code time} - {@code latlng}
	 * drops points with no GPS fix and carries no index/time marker of its own (see
	 * StreamService), so pairing it against the first N time entries is the closest reconstruction
	 * possible without changing that shape; this can drift for activities with GPS dropouts
	 * (accepted, documented limitation - see the plan doc).
	 */
	@SuppressWarnings("unchecked")
	private List<RecordRow> buildRecordRows(Activity activity, StreamsResponse streams) {
		Map<String, Object> fields = streams.fields();
		List<Number> time = (List<Number>) fields.get("time");
		if (time == null || time.isEmpty()) {
			return List.of();
		}
		List<List<Number>> latlng = (List<List<Number>>) fields.get("latlng");
		List<Number> power = (List<Number>) fields.get("power");
		List<Number> heartrate = (List<Number>) fields.get("heartrate");
		List<Number> cadence = (List<Number>) fields.get("cadence");
		List<Number> altitude = (List<Number>) fields.get("altitude");
		List<Number> distance = (List<Number>) fields.get("distance");
		List<Number> speed = (List<Number>) fields.get("speed");
		List<Number> airTemp = (List<Number>) fields.get("air_temp");
		List<Number> humidity = (List<Number>) fields.get("humidity");
		List<Number> coreTemp = (List<Number>) fields.get("core_temp");
		List<Number> skinTemp = (List<Number>) fields.get("skin_temp");
		List<Number> heatStrain = (List<Number>) fields.get("heat_strain");

		List<RecordRow> rows = new ArrayList<>(time.size());
		for (int i = 0; i < time.size(); i++) {
			int t = time.get(i).intValue();
			Double lat = null;
			Double lng = null;
			if (latlng != null && i < latlng.size()) {
				List<Number> pair = latlng.get(i);
				lat = pair.get(0) != null ? pair.get(0).doubleValue() : null;
				lng = pair.get(1) != null ? pair.get(1).doubleValue() : null;
			}
			rows.add(new RecordRow(
					activity.getId(),
					Timestamp.from(activity.getStartDate().plusSeconds(t)),
					t,
					intAt(power, i), intAt(heartrate, i), intAt(cadence, i),
					dblAt(altitude, i), lat, lng, dblAt(speed, i), dblAt(distance, i),
					dblAt(airTemp, i), intAt(humidity, i), dblAt(coreTemp, i), dblAt(skinTemp, i), dblAt(heatStrain, i)));
		}
		return rows;
	}

	private static Integer intAt(List<Number> list, int i) {
		if (list == null || i >= list.size() || list.get(i) == null) {
			return null;
		}
		return list.get(i).intValue();
	}

	private static Double dblAt(List<Number> list, int i) {
		if (list == null || i >= list.size() || list.get(i) == null) {
			return null;
		}
		return list.get(i).doubleValue();
	}

	/** PR #707 review (finding 3): imported activities get their bike link at row creation,
	 * bypassing ActivityService.updateActivity's per-link gear deltas, so the same hours/ride
	 * totals are added here in one aggregated pass - after resolveDeferredLinks, so an
	 * activity the import marks as a duplicate (via a deferred primary link) is already
	 * excluded by the query, exactly like deleteAllActivities' backout excludes it: import and
	 * delete cancel to zero. Distance is deliberately not re-added - a bike's distance_km
	 * arrives from the export already lifetime-summed, unlike hours/rides. Mirrors backend's
	 * dataexport/import_reader.py _add_imported_bike_totals. */
	private void addImportedGearTotals(User athlete, List<String> newActivityIds, List<com.cadence.api.gear.Component> newComponents) {
		if (newActivityIds.isEmpty() && newComponents.isEmpty()) {
			return;
		}
		// One trailing transaction for the gear aggregation; component counts are small by
		// construction (they're a per-bike handful at most), so this stays far from the
		// per-activity record-writing batches above.
		transactionTemplate.executeWithoutResult(status -> {
			List<GearMileageService.RideRow> importedRows = newActivityIds.isEmpty() ? List.of()
					: GearMileageService.rowStream(
							activityRepository.findVisibleBikeGearRowsByIds(newActivityIds.toArray(String[]::new)));
			Map<String, double[]> bikeTotals = new HashMap<>();
			for (GearMileageService.RideRow row : importedRows) {
				double[] totals = bikeTotals.computeIfAbsent(row.bikeId(), k -> new double[2]);
				totals[0] = Math.round((totals[0] + GearMileageService.roundGearHours(row.timeSeconds())) * 100.0) / 100.0;
				totals[1] += 1;
			}
			bikeTotals.forEach((bikeId, totals) -> gearMileageService.addBikeTotals(bikeId, totals[0], (int) totals[1]));
			// #690: components take the same ride contributions in the same aggregated pass, so
			// the import's up-front add mirrors what the incremental link paths would have done.
			// Pre-existing components see only the imported rides (their pre-import rides were
			// already counted when they arrived); the run's new components backfill over ALL
			// visible rides in their windows instead - the import-path twin of the
			// create-with-past-installedOn rule. The two sets are disjoint, so no ride can
			// reach the same component twice.
			// (id compare, not entity equals - the list holds the entities created earlier, the
			// query returns fresh instances).
			java.util.Set<String> newComponentIds = newComponents.stream().map(com.cadence.api.gear.Component::getId)
					.collect(java.util.stream.Collectors.toSet());
			List<com.cadence.api.gear.Component> preExisting = componentRepository.findByAthleteIdOrderByIdDesc(athlete.getId())
					.stream().filter(c -> !newComponentIds.contains(c.getId())).toList();
			gearMileageService.addComponentTotals(preExisting, importedRows);
			if (!newComponents.isEmpty()) {
				List<GearMileageService.RideRow> allRows = GearMileageService.rowStream(
						activityRepository.findVisibleBikeGearRowsByAthleteId(athlete.getId()));
				gearMileageService.addComponentTotals(newComponents, allRows);
			}
		});
	}

	private void resolveDeferredLinks(List<DeferredActivityLink> links, Map<String, String> activityIdMap) {
		for (DeferredActivityLink link : links) {
			String newTargetId = activityIdMap.get(link.oldTargetId());
			if (newTargetId == null) {
				continue; // the referenced activity wasn't part of this import
			}
			transactionTemplate.executeWithoutResult(status -> {
				Activity child = activityRepository.getReferenceById(link.newChildId());
				Activity target = activityRepository.getReferenceById(newTargetId);
				if (link.isParent()) {
					child.setParentActivity(target);
				}
				else {
					child.setPrimaryActivity(target);
				}
				activityRepository.save(child);
			});
		}
	}

	private void importCourses(
			JsonParser parser, User athlete, Map<String, String> activityIdMap, Map<String, String> courseIdMap,
			Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			com.cadence.api.export.dto.CourseExportEntry entry = parser.readValueAs(com.cadence.api.export.dto.CourseExportEntry.class);
			try {
				String newSourceActivityId = entry.sourceActivityId() != null ? activityIdMap.get(entry.sourceActivityId()) : null;
				transactionTemplate.executeWithoutResult(status -> {
					var created = courseService.importCourse(athlete, entry, newSourceActivityId);
					courseIdMap.put(entry.id(), created.getId());
				});
				counts.courses++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped course import", e);
			}
			progress.tick();
		}
	}

	/** Single-level threading and the export writing oldest-first together guarantee a top-level
	 * comment is always created before any reply to it, so one forward pass (no deferred-link
	 * pass, unlike activities' parent/primary links) is enough to resolve parentId. authorId
	 * isn't carried over - every imported comment is attributed to the importing athlete, same
	 * as the Python backend's import_reader.py. Not wrapped in startSection/progress - comments
	 * are written/read inside the "races" step, see ExportWriter.writeRaceComments. */
	private void importRaceComments(JsonParser parser, Map<String, String> raceIdMap, Counts counts) {
		Map<String, String> commentsByOldId = new HashMap<>();
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			com.cadence.api.export.dto.RaceCommentExportEntry entry =
					parser.readValueAs(com.cadence.api.export.dto.RaceCommentExportEntry.class);
			String raceId = raceIdMap.get(entry.raceId());
			if (raceId == null) {
				counts.skipped++;
				continue;
			}
			try {
				String[] newId = new String[1];
				transactionTemplate.executeWithoutResult(status -> {
					Race race = raceService.getRace(raceId);
					RaceComment created = new RaceComment();
					created.setRace(race);
					created.setAuthor(race.getAthlete());
					created.setRole(entry.role() != null ? RaceCommentRole.fromWireValue(entry.role()) : RaceCommentRole.ATHLETE);
					created.setText(entry.text());
					created.setWeek(entry.week());
					created.setParent(entry.parentId() != null && commentsByOldId.get(entry.parentId()) != null
							? raceCommentRepository.findById(commentsByOldId.get(entry.parentId())).orElse(null)
							: null);
					raceCommentRepository.save(created);
					newId[0] = created.getId();
				});
				commentsByOldId.put(entry.id(), newId[0]);
				counts.raceComments++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped race comment import", e);
			}
		}
	}

	private void importRaces(
			JsonParser parser, User athlete, Map<String, String> activityIdMap, Map<String, String> courseIdMap,
			Map<String, String> raceIdMap, Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			RaceResponse rr = parser.readValueAs(RaceResponse.class);
			try {
				String newActivityId = rr.activityId() != null ? activityIdMap.get(rr.activityId()) : null;
				String newCourseId = rr.courseId() != null ? courseIdMap.get(rr.courseId()) : null;
				transactionTemplate.executeWithoutResult(status -> {
					// keySessionTagId is deliberately left null: tags aren't part of this export/import
					// pipeline (no id-remapping map for them like courseIdMap/activityIdMap), so the old
					// tag id wouldn't resolve to anything in the destination athlete's own tags.
					Race created = raceService.createRace(athlete,
							new RaceCreateRequest(rr.name(), rr.date(), rr.sport() == null || rr.sport().isBlank() ? null : rr.sport(),
									rr.distanceKm(), rr.goalTime(), rr.resultTime(), newActivityId, rr.url(), rr.resultsUrl(),
									rr.notes(), rr.priority(), newCourseId, null, rr.targetPower(), rr.blockWeeksRequested(),
									rr.baseWeeksRequested(), rr.buildWeeksRequested(), rr.peakWeeksRequested(), rr.taperWeeksRequested()));
					raceIdMap.put(rr.id(), created.getId());
				});
				counts.races++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped race import", e);
			}
			progress.tick();
		}
	}

	private void importScheduledWorkouts(JsonParser parser, User athlete, Map<String, Workout> workoutsByOldId,
			Map<String, String> activityIdMap, Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			ScheduledWorkoutResponse sr = parser.readValueAs(ScheduledWorkoutResponse.class);
			Workout workout = workoutsByOldId.get(sr.workoutId());
			if (workout == null) {
				counts.skipped++;
				progress.tick();
				continue;
			}
			try {
				transactionTemplate.executeWithoutResult(status -> {
					ScheduledWorkout scheduled = schedulingService.schedule(
							athlete.getId(), workout.getId(), athlete.getId(), sr.date(), sr.timeOfDay(), sr.notes());
					String newActivityId = sr.activityId() != null ? activityIdMap.get(sr.activityId()) : null;
					// A MISSED original status has no direct settable path via SchedulingService - it
					// comes back PLANNED, a minor accepted gap (see plan doc).
					if (newActivityId != null) {
						schedulingService.update(scheduled, null, newActivityId);
					}
				});
				counts.scheduledWorkouts++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped scheduled workout import", e);
			}
			progress.tick();
		}
	}

	/** Carries over the source athlete's own threshold-history ledger, re-linked to the newly-
	 * created activity ids - the only way an imported activity's own zones stay historically
	 * accurate now that there's no per-activity snapshot column to fall back to (see
	 * ExportWriter.writeThresholdHistory). Deliberately does NOT run the windowed recompute
	 * (ThresholdHistoryService.recomputeForActivity) against these activities or touch the
	 * importing athlete's own live profile/ledger - an imported activity's own zones should
	 * reflect what was actually true for that effort when it happened, not get re-derived against
	 * a possibly-unrelated athlete's current fitness. A file exported before this feature existed
	 * has no "threshold_history" section at all - those activities simply end up with no history
	 * entries (zones with no activity-scoped reference), same graceful degradation as any other
	 * schema-evolution gap in this reader. */
	private void importThresholdHistory(
			JsonParser parser, User athlete, Map<String, String> activityIdMap, Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			ThresholdHistoryExportEntry entry = parser.readValueAs(ThresholdHistoryExportEntry.class);
			// A row with no sourceActivityId at all is a manually-entered value (see
			// ThresholdHistoryService.recordManualValue), not a malformed or unmapped reference -
			// it imports with sourceActivity=null, same as it was on the source athlete. Only a
			// row that *had* a source activity but whose id isn't in activityIdMap (that activity
			// failed to import, or wasn't included in a sport-filtered export) is a genuinely
			// dangling reference and gets skipped.
			String rawSourceActivityId = entry.sourceActivityId();
			String newActivityId = rawSourceActivityId != null ? activityIdMap.get(rawSourceActivityId) : null;
			if (entry.effectiveFrom() == null || (rawSourceActivityId != null && newActivityId == null)) {
				counts.skipped++;
				progress.tick();
				continue;
			}
			try {
				transactionTemplate.executeWithoutResult(status -> {
					ThresholdHistory row = new ThresholdHistory();
					row.setAthlete(athlete);
					row.setField(entry.field());
					row.setValueNumeric(entry.valueNumeric());
					row.setValuePace(entry.valuePace() != null ? entry.valuePace() : "");
					row.setSourceActivity(newActivityId != null ? activityRepository.getReferenceById(newActivityId) : null);
					row.setEffectiveFrom(entry.effectiveFrom());
					// A file exported before currentFrom existed has no such key - effectiveFrom
					// is the same non-regressing fallback the migration backfilled existing rows
					// with.
					row.setCurrentFrom(entry.currentFrom() != null ? entry.currentFrom() : entry.effectiveFrom());
					// A file exported before `kind` existed has no such key - infer it the same way
					// V90 backfilled existing rows: no source activity means manual, otherwise
					// measured (can't have been "decayed" - that kind doesn't exist yet either).
					row.setKind(entry.kind() != null ? entry.kind()
							: rawSourceActivityId == null ? ThresholdHistoryKind.MANUAL : ThresholdHistoryKind.MEASURED);
					thresholdHistoryRepository.save(row);
				});
				counts.thresholdHistory++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped threshold history import", e);
			}
			progress.tick();
		}
	}

	/** Issue #616: carries over the activities excluded from threshold detection (see
	 * ExportWriter.writeThresholdExclusions), re-linked to the new activity ids. Like
	 * importThresholdHistory this writes the rows verbatim and rebuilds nothing - the imported
	 * ledger already reflects the exclusions, and these only keep it that way through a later
	 * rebuild. A row whose activity wasn't imported, or whose field isn't a threshold field, is
	 * skipped. insertIfAbsent so re-importing the athlete's own export (activityIdMap pointing at
	 * an existing, deduped activity that's already excluded) neither duplicates nor fails. A file
	 * exported before this section existed has none, and imports with no exclusions. */
	private void importThresholdExclusions(
			JsonParser parser, User athlete, Map<String, String> activityIdMap, Counts counts) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			var entry = parser.readValueAs(com.cadence.api.export.dto.ThresholdExclusionExportEntry.class);
			String newActivityId = entry.activityId() != null ? activityIdMap.get(entry.activityId()) : null;
			ThresholdField field;
			try {
				field = entry.field() != null ? ThresholdField.fromWireValue(entry.field()) : null;
			}
			catch (IllegalArgumentException e) {
				field = null;
			}
			if (newActivityId == null || field == null) {
				counts.skipped++;
				continue;
			}
			String wireField = field.wireValue();
			try {
				transactionTemplate.executeWithoutResult(status -> excludedThresholdCandidateRepository
						.insertIfAbsent(athlete.getId(), wireField, newActivityId, null));
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped threshold exclusion import", e);
			}
		}
	}

	/** Carries over the source athlete's own already-computed, already-capped best-effort rows
	 * verbatim (re-linked to the newly-created activity ids) - the only way an import gives a
	 * populated Best Efforts / Top Efforts screen without a post-import recompute (see
	 * ExportWriter.writeBestEfforts). A row whose activity wasn't part of this import (not
	 * included in a sport-filtered export, or its own import failed) is skipped - unlike
	 * threshold history, every BestEffort row always has a source activity, so there's no
	 * "manually entered" case to special-case here. Per-row save (not a bulk insert) so a
	 * (athlete, kind, window, activity) uniqueness collision - re-importing the same athlete's
	 * own already-existing data, where activityIdMap points at an existing, deduped activity -
	 * is caught and skipped like any other per-row failure, not aborted. */
	private void importBestEfforts(
			JsonParser parser, User athlete, Map<String, String> activityIdMap, Counts counts, Progress progress) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			BestEffortExportEntry entry = parser.readValueAs(BestEffortExportEntry.class);
			String newActivityId = activityIdMap.get(entry.activityId());
			if (newActivityId == null) {
				counts.skipped++;
				progress.tick();
				continue;
			}
			try {
				transactionTemplate.executeWithoutResult(status -> {
					BestEffort row = new BestEffort();
					row.setAthlete(athlete);
					row.setKind(entry.kind());
					row.setWindow(entry.window());
					row.setValue(entry.value());
					row.setUnit(entry.unit());
					row.setDate(entry.date());
					row.setActivity(activityRepository.getReferenceById(newActivityId));
					bestEffortRepository.save(row);
				});
				counts.bestEfforts++;
			}
			catch (Exception e) {
				counts.skipped++;
				log.warn("Skipped best effort import", e);
			}
			progress.tick();
		}
	}

	/** Applies the file's "profile" section (see ExportWriter.writeProfile-equivalent block in
	 * write()) onto the *importing* athlete's own live profile fields - present only for a file
	 * exported with includeProfile=true. Deliberately overwrites whatever the importing athlete
	 * already had set: the file only has this section at all because the exporting athlete
	 * explicitly opted in, so applying it is the whole point, not a surprise side effect of
	 * importing their training data (contrast importThresholdHistory, which never touches these
	 * same fields precisely because it isn't opt-in). */
	private void importProfile(JsonParser parser, User athlete) {
		ProfileExportEntry entry = parser.readValueAs(ProfileExportEntry.class);
		transactionTemplate.executeWithoutResult(status -> {
			User managed = userRepository.getReferenceById(athlete.getId());
			managed.setAge(entry.age());
			managed.setWeightKg(entry.weightKg());
			managed.setFtp(entry.ftp());
			managed.setCriticalRunPower(entry.criticalRunPower());
			managed.setThresholdPace(entry.thresholdPace() != null ? entry.thresholdPace() : "");
			managed.setLthr(entry.lthr());
			managed.setMaxHr(entry.maxHr());
			managed.setRestingHr(entry.restingHr());
			userRepository.save(managed);
		});
	}

	/** Applies the file's "zones" section - replaces (not merges) the importing athlete's own
	 * ZoneSet row for each type present in the file, same overwrite-on-purpose reasoning as
	 * importProfile. A type missing from the file (the exporting athlete never opened the Zones
	 * editor for it) leaves that type's existing row, if any, untouched. */
	private void importZones(JsonParser parser, User athlete) {
		while (parser.nextToken() != JsonToken.END_ARRAY) {
			ZoneSetExportEntry entry = parser.readValueAs(ZoneSetExportEntry.class);
			transactionTemplate.executeWithoutResult(status -> {
				ZoneSet zoneSet = zoneSetRepository.findByAthleteIdAndType(athlete.getId(), entry.type())
						.orElseGet(() -> {
							ZoneSet created = new ZoneSet();
							created.setAthlete(userRepository.getReferenceById(athlete.getId()));
							created.setType(entry.type());
							return created;
						});
				zoneSet.setZones(entry.zones());
				zoneSetRepository.save(zoneSet);
			});
		}
	}
}
