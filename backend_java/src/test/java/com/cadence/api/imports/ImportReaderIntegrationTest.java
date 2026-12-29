package com.cadence.api.imports;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.Lap;
import com.cadence.api.activities.LapRepository;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.activities.TagService;
import com.cadence.api.activities.dto.ActivityResponse;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.Zone;
import com.cadence.api.athletes.ZoneSet;
import com.cadence.api.athletes.ZoneSetRepository;
import com.cadence.api.athletes.ZoneType;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.export.ExportWriter;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeKind;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.gear.Component;
import com.cadence.api.gear.ComponentRepository;
import com.cadence.api.gear.Shoe;
import com.cadence.api.gear.ShoeModel;
import com.cadence.api.gear.ShoeModelRepository;
import com.cadence.api.gear.ShoeModelVersion;
import com.cadence.api.gear.ShoeModelVersionRepository;
import com.cadence.api.gear.ShoeRepository;
import com.cadence.api.imports.dto.ImportCounts;
import com.cadence.api.races.Race;
import com.cadence.api.races.RaceRepository;
import com.cadence.api.scheduling.ScheduledWorkout;
import com.cadence.api.scheduling.ScheduledWorkoutRepository;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.workouts.StepEndType;
import com.cadence.api.workouts.StepKind;
import com.cadence.api.workouts.Workout;
import com.cadence.api.workouts.WorkoutRepository;
import com.cadence.api.workouts.WorkoutStep;
import java.io.BufferedOutputStream;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.zip.GZIPOutputStream;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import tools.jackson.core.JsonEncoding;
import tools.jackson.core.JsonGenerator;
import tools.jackson.databind.json.JsonMapper;

/** Exercises a real export -> import round trip: seed one athlete, export them, import the bytes
 * into a different, fresh athlete, and confirm every cross-reference got remapped to the new ids -
 * not just that rows exist. Includes a multisport parent/child pair specifically to exercise the
 * deferred parent_activity_id fixup (see ImportReader's Javadoc). */
class ImportReaderIntegrationTest extends IntegrationTest {

	@Autowired
	private ExportWriter exportWriter;
	@Autowired
	private ImportReader importReader;
	@Autowired
	private JsonMapper jsonMapper;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private ActivityService activityService;
	@Autowired
	private LapRepository lapRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private RaceRepository raceRepository;
	@Autowired
	private WorkoutRepository workoutRepository;
	@Autowired
	private ScheduledWorkoutRepository scheduledWorkoutRepository;
	@Autowired
	private BikeRepository bikeRepository;
	@Autowired
	private ComponentRepository componentRepository;
	@Autowired
	private ShoeRepository shoeRepository;
	@Autowired
	private ShoeModelRepository shoeModelRepository;
	@Autowired
	private ShoeModelVersionRepository shoeModelVersionRepository;
	@Autowired
	private TagService tagService;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;
	@Autowired
	private ZoneSetRepository zoneSetRepository;

	private User newUser(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test User " + email);
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	@Test
	void roundTripsEveryCategoryWithRemappedReferences() throws IOException {
		User source = newUser("import-source@example.cc");
		User target = newUser("import-target@example.cc");

		Bike bike = new Bike();
		bike.setAthlete(source);
		bike.setName("Road bike");
		bike.setKind(BikeKind.ROAD);
		bike = bikeRepository.save(bike);

		Component component = new Component();
		component.setBike(bike);
		component.setName("Chain");
		componentRepository.save(component);

		ShoeModel shoeModel = new ShoeModel();
		shoeModel.setManufacturer("ImportTestCo");
		shoeModel.setModel("Roundtrip");
		shoeModel = shoeModelRepository.save(shoeModel);
		ShoeModelVersion smv = new ShoeModelVersion();
		smv.setShoeModel(shoeModel);
		smv.setVersion("v3");
		smv = shoeModelVersionRepository.save(smv);
		Shoe shoe = new Shoe();
		shoe.setAthlete(source);
		shoe.setShoeModelVersion(smv);
		shoe.setName("Daily trainer");
		shoeRepository.save(shoe);

		Workout workout = new Workout();
		workout.setCreatedBy(source);
		workout.setName("VO2 intervals");
		workout.setSport(Sport.RUN);
		WorkoutStep step = new WorkoutStep();
		step.setWorkout(workout);
		step.setOrder(0);
		step.setKind(StepKind.BLOCK);
		step.setEndType(StepEndType.TIME);
		step.setDuration(300);
		workout.getSteps().add(step);
		workout = workoutRepository.save(workout);

		Activity parent = new Activity();
		parent.setAthlete(source);
		parent.setSport(Sport.MULTISPORT);
		parent.setName("Triathlon");
		parent.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		parent = activityRepository.save(parent);

		Activity child = new Activity();
		child.setAthlete(source);
		child.setSport(Sport.RUN);
		child.setName("Bike leg");
		child.setStartDate(Instant.parse("2026-01-01T08:00:00Z"));
		child.setParentActivity(parent);
		child.setWorkout(workout);
		child.setShoe(shoe);
		child = activityRepository.save(child);

		Lap lap = new Lap();
		lap.setActivity(child);
		lap.setIndex(0);
		lap.setDuration(600);
		lap.setDistanceKm(2.0);
		lapRepository.save(lap);

		Record record = new Record();
		record.setId(new RecordId(child.getId(), Instant.parse("2026-01-01T08:00:00Z")));
		record.setActivity(child);
		record.setT(0);
		record.setPower(200);
		record.setHeartrate(140);
		recordRepository.save(record);

		tagService.attachTag(child, source, null, "race");

		Race race = new Race();
		race.setAthlete(source);
		race.setName("Local 10k");
		race.setDate(LocalDate.of(2026, 1, 1));
		race.setActivity(child);
		raceRepository.save(race);

		ScheduledWorkout scheduled = new ScheduledWorkout();
		scheduled.setWorkout(workout);
		scheduled.setAthlete(source);
		scheduled.setDate(LocalDate.of(2026, 1, 1));
		scheduled.setActivity(child);
		scheduledWorkoutRepository.save(scheduled);

		ThresholdHistory thresholdEntry = new ThresholdHistory();
		thresholdEntry.setAthlete(source);
		thresholdEntry.setField(ThresholdField.THRESHOLD_PACE);
		thresholdEntry.setValuePace("4:30");
		thresholdEntry.setSourceActivity(child);
		thresholdEntry.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		thresholdEntry.setCurrentFrom(LocalDate.of(2026, 1, 1));
		thresholdHistoryRepository.save(thresholdEntry);

		Path file = Files.createTempFile("import-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			ImportCounts counts = importReader.read(target.getId(), file);

			assertThat(counts.activitiesImported()).isEqualTo(2);
			assertThat(counts.racesImported()).isEqualTo(1);
			assertThat(counts.workoutsImported()).isEqualTo(1);
			assertThat(counts.scheduledWorkoutsImported()).isEqualTo(1);
			assertThat(counts.bikesImported()).isEqualTo(1);
			assertThat(counts.shoesImported()).isEqualTo(1);
			assertThat(counts.componentsImported()).isEqualTo(1);
			assertThat(counts.thresholdHistoryImported()).isEqualTo(1);
			assertThat(counts.itemsSkipped()).isZero();

			List<Activity> imported = activityRepository.findByAthleteIdOrderByStartDate(target.getId());
			assertThat(imported).hasSize(2);
			Activity importedChild = imported.stream().filter(a -> a.getName().equals("Bike leg")).findFirst().orElseThrow();
			Activity importedParent = imported.stream().filter(a -> a.getName().equals("Triathlon")).findFirst().orElseThrow();

			assertThat(importedChild.getId()).isNotEqualTo(child.getId());
			assertThat(importedChild.getParentActivity()).isNotNull();
			assertThat(importedChild.getParentActivity().getId()).isEqualTo(importedParent.getId());
			assertThat(importedChild.getWorkout()).isNotNull();
			assertThat(importedChild.getWorkout().getId()).isNotEqualTo(workout.getId());
			assertThat(importedChild.getShoe()).isNotNull();
			assertThat(importedChild.getShoe().getId()).isNotEqualTo(shoe.getId());

			assertThat(lapRepository.findByActivityIdOrderByIndex(importedChild.getId())).hasSize(1);
			assertThat(recordRepository.findByActivityIdOrderByT(importedChild.getId())).hasSize(1);

			ActivityResponse importedChildResponse = activityService.toResponse(importedChild);
			assertThat(importedChildResponse.tags()).containsExactly("race");

			List<Race> importedRaces = raceRepository.findByAthleteIdOrderByDateAsc(target.getId());
			assertThat(importedRaces).hasSize(1);
			assertThat(importedRaces.get(0).getActivity().getId()).isEqualTo(importedChild.getId());

			List<Workout> importedWorkouts = workoutRepository.findByCreatedByIdOrderByIdDesc(target.getId());
			assertThat(importedWorkouts).hasSize(1);

			List<ScheduledWorkout> importedScheduled = scheduledWorkoutRepository.findByAthleteIdOrderByDate(target.getId());
			assertThat(importedScheduled).hasSize(1);
			assertThat(importedScheduled.get(0).getActivity().getId()).isEqualTo(importedChild.getId());
			assertThat(importedScheduled.get(0).getWorkout().getId()).isEqualTo(importedWorkouts.get(0).getId());

			List<ThresholdHistory> importedThresholdHistory = thresholdHistoryRepository.findBySourceActivityId(importedChild.getId());
			assertThat(importedThresholdHistory).hasSize(1);
			assertThat(importedThresholdHistory.get(0).getField()).isEqualTo(ThresholdField.THRESHOLD_PACE);
			assertThat(importedThresholdHistory.get(0).getValuePace()).isEqualTo("4:30");
			assertThat(importedThresholdHistory.get(0).getAthlete().getId()).isEqualTo(target.getId());
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void reimportingTheSameAthletesOwnExportDoesNotDuplicateActivities() throws IOException {
		// Found live: re-importing an athlete's own already-existing data (e.g. testing the
		// export/import round trip against a live account) silently duplicated every activity,
		// since import never matched against what the target already had.
		User athlete = newUser("dedup-target@example.cc");
		Activity run = new Activity();
		run.setAthlete(athlete);
		run.setSport(Sport.RUN);
		run.setName("Morning run");
		run.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		run.setMovingTime(1800);
		run.setDistanceKm(5.0);
		activityRepository.save(run);

		Activity ride = new Activity();
		ride.setAthlete(athlete);
		ride.setSport(Sport.BIKE);
		ride.setName("Evening ride");
		ride.setStartDate(Instant.parse("2026-01-02T18:00:00Z"));
		ride.setMovingTime(3600);
		ride.setDistanceKm(30.0);
		activityRepository.save(ride);

		int before = activityRepository.findByAthleteIdOrderByStartDate(athlete.getId()).size();

		Path file = Files.createTempFile("import-dedup-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(athlete.getId(), null, generator);
			}

			ImportCounts counts = importReader.read(athlete.getId(), file);

			assertThat(counts.activitiesImported()).isZero();
			assertThat(counts.itemsSkipped()).isEqualTo(2);
			assertThat(activityRepository.findByAthleteIdOrderByStartDate(athlete.getId())).hasSize(before);
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void anActivityThatNoLongerMatchesIsReimportedNotDeduped() throws IOException {
		User athlete = newUser("dedup-changed-target@example.cc");
		Activity run = new Activity();
		run.setAthlete(athlete);
		run.setSport(Sport.RUN);
		run.setName("Morning run");
		run.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		run.setMovingTime(1800);
		run.setDistanceKm(5.0);
		run = activityRepository.save(run);

		Path file = Files.createTempFile("import-dedup-changed-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(athlete.getId(), null, generator);
			}

			// The athlete's own copy changed after the export was taken - the exported (stale)
			// version no longer matches anything currently on the account, so it must import as
			// a new activity rather than being silently treated as a duplicate.
			run.setDistanceKm(8.0);
			activityRepository.save(run);
			int before = activityRepository.findByAthleteIdOrderByStartDate(athlete.getId()).size();

			ImportCounts counts = importReader.read(athlete.getId(), file);

			assertThat(counts.activitiesImported()).isEqualTo(1);
			assertThat(activityRepository.findByAthleteIdOrderByStartDate(athlete.getId())).hasSize(before + 1);
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void readCallsOnStepForEverySectionInOrderEvenWithNoData() throws Exception {
		User source = new User();
		source.setEmail("import-progress-steps-source@example.cc");
		source.setName("Source");
		source.setPassword("irrelevant-for-this-test");
		source = userRepository.save(source);

		User target = new User();
		target.setEmail("import-progress-steps-target@example.cc");
		target.setName("Target");
		target.setPassword("irrelevant-for-this-test");
		target = userRepository.save(target);

		Path file = Files.createTempFile("import-progress-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			List<String> seen = new ArrayList<>();
			importReader.read(target.getId(), file, seen::add);

			assertThat(seen).containsExactly("equipment", "workouts", "activities", "courses", "races",
					"scheduled_workouts", "threshold_history", "best_efforts");
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void readCallsOnTotalAndOnProgressReachingTheFullItemCount() throws Exception {
		// 1 activity, 1 race, 1 workout, 1 scheduled_workout, 1 bike, 1 shoe, 1 component = 7,
		// read straight from the source file's own "counts" metadata block (see ExportWriter).
		User source = newUser("import-progress-items-source@example.cc");
		User target = newUser("import-progress-items-target@example.cc");

		Bike bike = new Bike();
		bike.setAthlete(source);
		bike.setName("Road bike");
		bike.setKind(BikeKind.ROAD);
		bike = bikeRepository.save(bike);

		Component component = new Component();
		component.setBike(bike);
		component.setName("Chain");
		componentRepository.save(component);

		ShoeModel shoeModel = new ShoeModel();
		shoeModel.setManufacturer("ImportProgressCo");
		shoeModel.setModel("Roundtrip");
		shoeModel = shoeModelRepository.save(shoeModel);
		ShoeModelVersion smv = new ShoeModelVersion();
		smv.setShoeModel(shoeModel);
		smv.setVersion("v1");
		smv = shoeModelVersionRepository.save(smv);
		Shoe shoe = new Shoe();
		shoe.setAthlete(source);
		shoe.setShoeModelVersion(smv);
		shoe.setName("Daily trainer");
		shoeRepository.save(shoe);

		Workout workout = new Workout();
		workout.setCreatedBy(source);
		workout.setName("Tempo Run");
		workout.setSport(Sport.RUN);
		workout = workoutRepository.save(workout);

		Activity activity = new Activity();
		activity.setAthlete(source);
		activity.setSport(Sport.RUN);
		activity.setName("Morning Run");
		activity.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		activity = activityRepository.save(activity);

		Race race = new Race();
		race.setAthlete(source);
		race.setName("Local 10k");
		race.setDate(LocalDate.of(2026, 1, 1));
		race.setActivity(activity);
		raceRepository.save(race);

		ScheduledWorkout scheduled = new ScheduledWorkout();
		scheduled.setWorkout(workout);
		scheduled.setAthlete(source);
		scheduled.setDate(LocalDate.of(2026, 1, 1));
		scheduled.setActivity(activity);
		scheduledWorkoutRepository.save(scheduled);

		Path file = Files.createTempFile("import-progress-items-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			// onTotal/onProgress are scoped to the *current* section, not a blend across all of
			// them - equipment (bike+shoe+component) totals 3, every other section totals 1.
			List<String> events = new ArrayList<>();
			importReader.read(target.getId(), file, step -> events.add("step:" + step),
					total -> events.add("total:" + total), processed -> events.add("progress:" + processed));

			assertThat(events).containsExactly(
					"step:equipment", "total:3", "progress:3",
					"step:workouts", "total:1", "progress:1",
					"step:activities", "total:1", "progress:1",
					"step:courses", "total:0", "progress:0",
					"step:races", "total:1", "progress:1",
					"step:scheduled_workouts", "total:1", "progress:1",
					"step:threshold_history", "total:0", "progress:0",
					"step:best_efforts", "total:0", "progress:0");
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void readSkipsOnTotalForAFileWithNoCountsBlock() throws Exception {
		// A file exported before the "counts" field existed - onTotal should simply never fire
		// rather than crash or report a bogus 0.
		User target = newUser("import-progress-no-counts-target@example.cc");

		Path file = Files.createTempFile("import-progress-no-counts-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				generator.writeStartObject();
				generator.writeStringProperty("generated_at", Instant.now().toString());
				generator.writeStringProperty("athlete_id", "usr_doesnotmatter");
				generator.writeObjectPropertyStart("equipment");
				generator.writeArrayPropertyStart("bikes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("shoes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("components");
				generator.writeEndArray();
				generator.writeEndObject();
				generator.writeArrayPropertyStart("workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("activities");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("races");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("scheduled_workouts");
				generator.writeEndArray();
				generator.writeEndObject();
			}

			List<Integer> totals = new ArrayList<>();
			importReader.read(target.getId(), file, step -> { }, totals::add, processed -> { });

			assertThat(totals).isEmpty();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void importedActivityCarriesOverTheSourcesOwnHistoricalValueUnchanged() throws Exception {
		// threshold_history entries carry the source athlete's own historical values verbatim -
		// imported activities' zones should reflect what was actually true when they happened,
		// not get re-derived against the importing athlete's own (possibly unrelated) fitness.
		User source = newUser("threshold-history-roundtrip-source@example.cc");
		User target = newUser("threshold-history-roundtrip-target@example.cc");
		target.setFtp(222);
		target = userRepository.save(target);

		Activity ride = new Activity();
		ride.setAthlete(source);
		ride.setSport(Sport.BIKE);
		ride.setName("Ride");
		ride.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		ride = activityRepository.save(ride);

		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(source);
		entry.setField(ThresholdField.FTP);
		entry.setValueNumeric(250);
		entry.setSourceActivity(ride);
		entry.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		entry.setCurrentFrom(LocalDate.of(2026, 3, 1));
		entry.setKind(ThresholdHistoryKind.MEASURED);
		thresholdHistoryRepository.save(entry);

		Path file = Files.createTempFile("import-threshold-history-roundtrip-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			importReader.read(target.getId(), file);

			Activity importedActivity = activityRepository.findByAthleteIdOrderByStartDate(target.getId()).get(0);
			List<ThresholdHistory> importedEntries = thresholdHistoryRepository.findBySourceActivityId(importedActivity.getId());
			assertThat(importedEntries).hasSize(1);
			assertThat(importedEntries.get(0).getField()).isEqualTo(ThresholdField.FTP);
			assertThat(importedEntries.get(0).getValueNumeric()).isEqualTo(250);
			// currentFrom carries over too, distinct from effectiveFrom - not silently collapsed
			// to it, which would reintroduce the cascading-expiry bug on the imported copy.
			assertThat(importedEntries.get(0).getEffectiveFrom()).isEqualTo(LocalDate.of(2026, 1, 1));
			assertThat(importedEntries.get(0).getCurrentFrom()).isEqualTo(LocalDate.of(2026, 3, 1));
			assertThat(importedEntries.get(0).getKind()).isEqualTo(ThresholdHistoryKind.MEASURED); // issue #483

			// The target's own live ftp is untouched by the import - only the ledger is populated.
			User reloadedTarget = userRepository.findById(target.getId()).orElseThrow();
			assertThat(reloadedTarget.getFtp()).isEqualTo(222);
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void importInvalidatesOnlyAffectedReplayAnchors() throws Exception {
		User source = newUser("import-anchor-source@example.cc");
		User target = newUser("import-anchor-target@example.cc");
		Activity ride = new Activity();
		ride.setAthlete(source);
		ride.setSport(Sport.BIKE);
		ride.setName("Ride");
		ride.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		activityRepository.save(ride);
		LocalDate day = LocalDate.of(2026, 1, 3);
		ThresholdHistory manual = new ThresholdHistory();
		manual.setAthlete(source);
		manual.setField(ThresholdField.CRITICAL_RUN_POWER);
		manual.setKind(ThresholdHistoryKind.MANUAL);
		manual.setValueNumeric(210);
		manual.setEffectiveFrom(day);
		manual.setCurrentFrom(day);
		thresholdHistoryRepository.save(manual);
		for (ThresholdField field : ThresholdField.values()) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(target);
			row.setField(field);
			row.setKind(ThresholdHistoryKind.MEASURED);
			row.setValueNumeric(230);
			row.setEffectiveFrom(day.plusDays(2));
			row.setCurrentFrom(day.plusDays(2));
			row.setReplayAnchor(true);
			thresholdHistoryRepository.save(row);
		}
		Path path = Files.createTempFile("import-anchors", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(path))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}
			importReader.read(target.getId(), path);
			for (ThresholdField field : ThresholdField.values()) {
				var row = thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(target.getId(), field).getFirst();
				assertThat(row.isReplayAnchor()).as(field.toString()).isEqualTo(field == ThresholdField.THRESHOLD_PACE);
			}
		} finally {
			Files.deleteIfExists(path);
		}
	}

	@Test
	void sameDayOrderAndCorrectionsSurviveImport() throws IOException {
		User source = newUser("history755-source@example.cc");
		User target = newUser("history755-target@example.cc");
		LocalDate day = LocalDate.of(2026, 1, 2);
		for (int watts : List.of(280, 290, 310)) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(source);
			row.setField(ThresholdField.FTP);
			row.setKind(ThresholdHistoryKind.MANUAL);
			row.setEffectiveFrom(day);
			row.setCurrentFrom(day);
			row.setValueNumeric(watts);
			row.setCorrectionOnly(watts == 310);
			thresholdHistoryRepository.save(row);
		}
		ThresholdHistory older = thresholdHistoryRepository.findByAthleteIdOrderByEffectiveFromAscIdAsc(source.getId()).get(0);
		older.setEffectiveFrom(day.minusDays(1));
		older = thresholdHistoryRepository.saveAndFlush(older);
		older.setEffectiveFrom(day);
		thresholdHistoryRepository.saveAndFlush(older);
		Path file = Files.createTempFile("history755", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(Files.newOutputStream(file)), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}
			try (var in = new java.util.zip.GZIPInputStream(Files.newInputStream(file))) {
				assertThat(jsonMapper.readTree(in).get("threshold_history").get(2).get("is_correction_only").asBoolean()).isTrue();
			}
			importReader.read(target.getId(), file);
			var rows = thresholdHistoryRepository.findByAthleteIdOrderByEffectiveFromAscIdAsc(target.getId());
			assertThat(rows).extracting(ThresholdHistory::getValueNumeric).containsExactly(280, 290, 310);
			assertThat(rows).extracting(ThresholdHistory::isCorrectionOnly).containsExactly(false, false, true);
			assertThat(thresholdHistoryRepository
					.findFirstByAthleteIdAndFieldAndCorrectionOnlyFalseOrderByEffectiveFromDescIdDesc(target.getId(), ThresholdField.FTP)
					.orElseThrow().getValueNumeric()).isEqualTo(290);
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void aManuallyEnteredValueRoundTripsWithNoSourceActivity() throws Exception {
		// sourceActivity=null (see ThresholdHistoryService.recordManualValue) - not a malformed
		// or unmapped reference, so this must NOT be treated as a dangling link and skipped.
		User source = newUser("threshold-manual-roundtrip-source@example.cc");
		User target = newUser("threshold-manual-roundtrip-target@example.cc");

		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(source);
		entry.setField(ThresholdField.FTP);
		entry.setValueNumeric(260);
		entry.setSourceActivity(null);
		entry.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		entry.setCurrentFrom(LocalDate.of(2026, 1, 1));
		entry.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(entry);

		Path file = Files.createTempFile("import-threshold-manual-roundtrip-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			ImportCounts counts = importReader.read(target.getId(), file);

			assertThat(counts.thresholdHistoryImported()).isEqualTo(1);
			assertThat(counts.itemsSkipped()).isZero();
			ThresholdHistory imported = thresholdHistoryRepository
					.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(target.getId(), ThresholdField.FTP).get(0);
			assertThat(imported.getValueNumeric()).isEqualTo(260);
			assertThat(imported.getSourceActivity()).isNull();
			assertThat(imported.getKind()).isEqualTo(ThresholdHistoryKind.MANUAL); // issue #483
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void aDanglingSourceActivityReferenceIsStillSkipped() throws Exception {
		// Unlike a manual entry (sourceActivityId absent from the row entirely), this row HAS a
		// sourceActivityId but no matching activity appears anywhere in the file - genuinely
		// unmappable (e.g. that specific activity failed to import), must still be skipped
		// rather than silently imported as a "manual" entry.
		User target = newUser("threshold-dangling-target@example.cc");
		Path file = Files.createTempFile("import-threshold-dangling-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				generator.writeStartObject();
				generator.writeStringProperty("generated_at", Instant.now().toString());
				generator.writeStringProperty("athlete_id", "usr_doesnotmatter");
				generator.writeObjectPropertyStart("equipment");
				generator.writeArrayPropertyStart("bikes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("shoes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("components");
				generator.writeEndArray();
				generator.writeEndObject();
				generator.writeArrayPropertyStart("workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("activities");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("races");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("scheduled_workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("threshold_history");
				generator.writePOJO(new com.cadence.api.export.dto.ThresholdHistoryExportEntry(
						ThresholdField.FTP, 260, "", "act_doesnotexist", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1), null, null));
				generator.writeEndArray();
				generator.writeEndObject();
			}

			ImportCounts counts = importReader.read(target.getId(), file);

			assertThat(counts.thresholdHistoryImported()).isZero();
			assertThat(counts.itemsSkipped()).isEqualTo(1);
			assertThat(thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
					target.getId(), ThresholdField.FTP)).isEmpty();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void aRowFromBeforeKindExistedInfersManualFromAnAbsentSourceActivity() throws Exception {
		// Issue #483: a file exported before `kind` existed has no such key on this row at all
		// (distinct from aFileExportedBeforeThisFeatureExistedImportsWithAnEmptyLedger's "no
		// threshold_history section at all") - must infer the same way V90's backfill did,
		// not default to "measured" just because the field is missing from the JSON.
		User target = newUser("threshold-legacy-kind-target@example.cc");
		Path file = Files.createTempFile("import-threshold-legacy-kind-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				generator.writeStartObject();
				generator.writeStringProperty("generated_at", Instant.now().toString());
				generator.writeStringProperty("athlete_id", "usr_doesnotmatter");
				generator.writeObjectPropertyStart("equipment");
				generator.writeArrayPropertyStart("bikes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("shoes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("components");
				generator.writeEndArray();
				generator.writeEndObject();
				generator.writeArrayPropertyStart("workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("activities");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("races");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("scheduled_workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("threshold_history");
				generator.writePOJO(java.util.Map.of("field", "ftp", "value_numeric", 260, "effective_from", "2026-01-01"));
				generator.writeEndArray();
				generator.writeEndObject();
			}

			importReader.read(target.getId(), file);

			ThresholdHistory imported = thresholdHistoryRepository
					.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(target.getId(), ThresholdField.FTP).get(0);
			assertThat(imported.getKind()).isEqualTo(ThresholdHistoryKind.MANUAL);
			assertThat(imported.isCorrectionOnly()).isFalse();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void aFileExportedBeforeThisFeatureExistedImportsWithAnEmptyLedger() throws Exception {
		// No "threshold_history" key at all in the source document - the pre-feature shape.
		User target = newUser("threshold-history-pre-feature-target@example.cc");

		Path file = Files.createTempFile("import-threshold-history-pre-feature-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				generator.writeStartObject();
				generator.writeStringProperty("generated_at", Instant.now().toString());
				generator.writeStringProperty("athlete_id", "usr_doesnotmatter");
				generator.writeObjectPropertyStart("equipment");
				generator.writeArrayPropertyStart("bikes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("shoes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("components");
				generator.writeEndArray();
				generator.writeEndObject();
				generator.writeArrayPropertyStart("workouts");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("activities");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("races");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("scheduled_workouts");
				generator.writeEndArray();
				generator.writeEndObject();
			}

			ImportCounts counts = importReader.read(target.getId(), file);
			assertThat(counts.thresholdHistoryImported()).isZero();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void includeProfileFalseByDefaultOmitsProfileAndZones() throws IOException {
		User source = newUser("profile-import-source@example.cc");
		source.setLthr(165);
		source = userRepository.save(source);
		ZoneSet heartRateZones = new ZoneSet();
		heartRateZones.setAthlete(source);
		heartRateZones.setType(ZoneType.HEART_RATE);
		heartRateZones.setZones(List.of(new Zone("Z1", 0, 60), new Zone("Z2", 61, 100)));
		zoneSetRepository.save(heartRateZones);

		// Already has its own real value - would visibly change if the gate didn't actually gate.
		User target = newUser("profile-import-target@example.cc");
		target.setLthr(150);
		target = userRepository.save(target);

		Path file = Files.createTempFile("import-profile-omitted-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}
			importReader.read(target.getId(), file);

			User reloaded = userRepository.findById(target.getId()).orElseThrow();
			assertThat(reloaded.getLthr()).isEqualTo(150);
			assertThat(zoneSetRepository.findByAthleteId(target.getId())).isEmpty();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void includeProfileTrueCarriesProfileAndZonesOntoTheImportingAthlete() throws IOException {
		User source = newUser("profile-import-source-2@example.cc");
		source.setAge(34);
		source.setWeightKg(70.5);
		source.setFtp(260);
		source.setCriticalRunPower(280);
		source.setThresholdPace("4:35");
		source.setLthr(165);
		source.setMaxHr(185);
		source.setRestingHr(48);
		source = userRepository.save(source);
		ZoneSet heartRateZones = new ZoneSet();
		heartRateZones.setAthlete(source);
		heartRateZones.setType(ZoneType.HEART_RATE);
		heartRateZones.setZones(List.of(new Zone("Z1", 0, 60), new Zone("Z2", 61, 100)));
		zoneSetRepository.save(heartRateZones);

		User target = newUser("profile-import-target-2@example.cc");

		Path file = Files.createTempFile("import-profile-included-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, true, generator, step -> { });
			}
			importReader.read(target.getId(), file);

			User reloaded = userRepository.findById(target.getId()).orElseThrow();
			assertThat(reloaded.getAge()).isEqualTo(34);
			assertThat(reloaded.getWeightKg()).isEqualTo(70.5);
			assertThat(reloaded.getFtp()).isEqualTo(260);
			assertThat(reloaded.getCriticalRunPower()).isEqualTo(280);
			assertThat(reloaded.getThresholdPace()).isEqualTo("4:35");
			assertThat(reloaded.getLthr()).isEqualTo(165);
			assertThat(reloaded.getMaxHr()).isEqualTo(185);
			assertThat(reloaded.getRestingHr()).isEqualTo(48);

			ZoneSet importedZoneSet = zoneSetRepository.findByAthleteIdAndType(target.getId(), ZoneType.HEART_RATE).orElseThrow();
			assertThat(importedZoneSet.getZones()).containsExactly(new Zone("Z1", 0, 60), new Zone("Z2", 61, 100));
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void importedBikeLinkedActivitiesGetTheirHoursAndRidesAndDeleteAllCancelsThem() throws IOException {
		// PR #707 review (finding 3): import links bikes at row creation, bypassing the
		// per-link gear deltas, so it re-adds the same hours/rides in one aggregated pass
		// afterwards - skipping activities the import marks as duplicates via a deferred
		// primary link (they contribute nothing), so a later delete-all cancels the import's
		// contribution exactly. Before the fix the imported bike sat at 0/0 and delete-all
		// drove it negative.
		User source = newUser("import-gear-source@example.cc");
		User target = newUser("import-gear-target@example.cc");

		Bike bike = new Bike();
		bike.setAthlete(source);
		bike.setName("Gear roundtrip bike");
		bike.setKind(BikeKind.ROAD);
		bike = bikeRepository.save(bike);

		Activity primary = new Activity();
		primary.setAthlete(source);
		primary.setSport(Sport.BIKE);
		primary.setName("Gear primary");
		primary.setStartDate(Instant.parse("2026-01-02T07:00:00Z"));
		primary.setDistanceKm(40.0);
		primary.setMovingTime(4200);
		primary.setElapsedSeconds(4200);
		primary = activityRepository.save(primary);

		Activity duplicate = new Activity();
		duplicate.setAthlete(source);
		duplicate.setSport(Sport.BIKE);
		duplicate.setName("Gear duplicate");
		duplicate.setStartDate(Instant.parse("2026-01-02T08:00:00Z"));
		duplicate.setDistanceKm(41.0);
		duplicate.setMovingTime(4500);
		duplicate.setElapsedSeconds(4500);
		duplicate = activityRepository.save(duplicate);

		// Real bookkeeping on the source side, so the export is a faithful file: link both,
		// then mark the second as a duplicate of the first (which retracts its totals).
		activityService.updateActivity(activityRepository.findById(primary.getId()).orElseThrow(),
				Map.of("bike_id", bike.getId()));
		activityService.updateActivity(activityRepository.findById(duplicate.getId()).orElseThrow(),
				Map.of("bike_id", bike.getId()));
		activityService.markDuplicate(duplicate.getId(), primary.getId());

		Path file = Files.createTempFile("import-gear-test", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			importReader.read(target.getId(), file);

			List<Activity> imported = activityRepository.findByAthleteIdOrderByStartDate(target.getId());
			assertThat(imported).hasSize(2); // distinct dedup keys - the duplicate isn't swallowed
			Activity importedDuplicate = imported.stream().filter(a -> a.getName().equals("Gear duplicate"))
					.findFirst().orElseThrow();
			assertThat(importedDuplicate.getPrimaryActivity()).isNotNull(); // deferred link applied
			List<Bike> targetBikes = bikeRepository.findByAthleteIdOrderByIdDesc(target.getId());
			assertThat(targetBikes).hasSize(1);
			Bike importedBike = targetBikes.get(0);
			assertThat(importedBike.getName()).isEqualTo("Gear roundtrip bike");
			assertThat(importedBike.getRides()).isEqualTo(1); // only the visible primary counts
			assertThat(importedBike.getHours()).isCloseTo(1.17, within(1e-6)); // 4200 s; the 4500 s duplicate adds nothing

			activityService.deleteAllActivities(target.getId());

			Bike after = bikeRepository.findById(importedBike.getId()).orElseThrow();
			assertThat(after.getRides()).isZero();
			assertThat(after.getHours()).isCloseTo(0.0, within(1e-6)); // the backout cancels the import exactly
		}
		finally {
			Files.deleteIfExists(file);
		}
	}
}
