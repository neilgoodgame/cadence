package com.cadence.api.imports;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.export.ExportWriter;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeKind;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.gear.Component;
import com.cadence.api.gear.ComponentInstallation;
import com.cadence.api.gear.ComponentInstallationRepository;
import com.cadence.api.gear.ComponentRepository;
import com.cadence.api.gear.dto.BikeResponse;
import com.cadence.api.imports.dto.ImportCounts;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.io.BufferedOutputStream;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;
import java.util.zip.GZIPOutputStream;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import tools.jackson.core.JsonEncoding;
import tools.jackson.core.JsonGenerator;
import tools.jackson.databind.json.JsonMapper;

/** Issue #690: the import takes both component file shapes. Pre-#690 entries (flat bike_id +
 * carried km, no "installations" key) import as fitted-today parts with their counters carried
 * verbatim - the today window excludes the file's past rides, so no auto-tracked totals change.
 * New-shape entries restore their installation windows (remapped bike ids) and the trailing
 * aggregation pass gives each component its in-window rides, duplicate-marked rides excluded -
 * then deleteAll cancels them exactly. Mirrors the Django ComponentImportTests / import-gear
 * round trip and ImportReaderIntegrationTest's file-building style. */
class ComponentImportIntegrationTest extends IntegrationTest {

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
	private BikeRepository bikeRepository;
	@Autowired
	private ComponentRepository componentRepository;
	@Autowired
	private ComponentInstallationRepository installationRepository;

	private User newUser(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test User " + email);
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	@Test
	void legacyShapedFileImportsFittedTodayComponentsAndSkipsTheOrphan() throws IOException {
		// A pre-#690 file: the mapped component's flat bike_id becomes a fitted-today window,
		// km arrives verbatim, and the file's January rides stay outside that window (no
		// auto-tracked change) while the bike itself still collects them. The component whose
		// bike did not arrive in the file cannot be placed - the pre-#690 skip, kept.
		User target = newUser("cmp690-legacy-import@example.cc");

		Path file = Files.createTempFile("cmp690-legacy-import", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				generator.writeStartObject();
				generator.writeStringProperty("generated_at", Instant.now().toString());
				generator.writeStringProperty("athlete_id", "usr_doesnotmatter");

				generator.writeObjectPropertyStart("equipment");
				// The real ExportWriter emits the whole BikeResponse POJO, so the hand-built
				// file does too - the record's primitive components (distance_km, hours, rides,
				// components) reject missing/null values on readValueAs, exactly as they would
				// on a genuine export file.
				generator.writePOJOProperty("bikes", List.of(new BikeResponse(
						"cmp690-bike-old", "usr_doesnotmatter", "Legacy Import Bike", BikeKind.ROAD,
						null, 120, 60.0, 40, 1)));
				generator.writeArrayPropertyStart("shoes");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("components");
				// Entry 1: legacy shape - bike_id, no installations key.
				generator.writeStartObject();
				generator.writeStringProperty("id", "cmp690-legacy-part");
				generator.writeStringProperty("name", "Legacy Import Chain");
				generator.writeStringProperty("model", "KMC X11");
				generator.writeNumberProperty("km", 100);
				generator.writeNumberProperty("limit_km", 3000);
				generator.writeStringProperty("bike_id", "cmp690-bike-old");
				generator.writeEndObject();
				// Entry 2: legacy shape whose bike did not arrive in the file.
				generator.writeStartObject();
				generator.writeStringProperty("id", "cmp690-legacy-orphan");
				generator.writeStringProperty("name", "Orphan Import Chain");
				generator.writeNumberProperty("km", 50);
				generator.writeStringProperty("bike_id", "cmp690-bike-ghost");
				generator.writeEndObject();
				generator.writeEndArray();
				generator.writeEndObject(); // closes equipment

				generator.writeArrayPropertyStart("workouts");
				generator.writeEndArray();

				generator.writeArrayPropertyStart("activities");
				writeManualBikeActivity(generator, "cmp690-act-old", "Legacy Import Ride",
						"2026-01-05T08:00:00Z", 40.0, 5400, "cmp690-bike-old");
				generator.writeEndArray();

				generator.writeArrayPropertyStart("races");
				generator.writeEndArray();
				generator.writeArrayPropertyStart("scheduled_workouts");
				generator.writeEndArray();
				generator.writeEndObject(); // closes the document
			}

			ImportCounts counts = importReader.read(target.getId(), file);

			assertThat(counts.bikesImported()).isEqualTo(1);
			assertThat(counts.componentsImported()).isEqualTo(1);
			assertThat(counts.activitiesImported()).isEqualTo(1);
			assertThat(counts.itemsSkipped()).isEqualTo(1); // the bike_ghost component

			List<Component> targetComponents = componentRepository.findByAthleteIdOrderByIdDesc(target.getId());
			assertThat(targetComponents).hasSize(1);
			Component imported = targetComponents.get(0);
			assertThat(imported.getType()).isEqualTo("other"); // no type in a legacy file
			assertThat(imported.getKm()).isEqualTo(100); // carried over, not recomputed
			assertThat(imported.getLimitKm()).isEqualTo(3000);
			assertThat(imported.getModel()).isEqualTo("KMC X11");

			List<ComponentInstallation> windows =
					installationRepository.findByComponentIdOrderByInstalledOnAsc(imported.getId());
			assertThat(windows).hasSize(1);
			assertThat(windows.get(0).getInstalledOn()).isEqualTo(LocalDate.now()); // fitted at import time
			assertThat(windows.get(0).getRemovedOn()).isNull();

			// The January ride must not reach the component (its window starts today)...
			assertThat(imported.getHours()).isCloseTo(0.0, within(1e-6));
			assertThat(imported.getRides()).isZero();
			// ...while the bike it rode on does collect it - proof the ride imported and linked.
			Bike importedBike = bikeRepository.findByAthleteIdOrderByIdDesc(target.getId()).get(0);
			assertThat(importedBike.getRides()).isEqualTo(1);
			assertThat(importedBike.getHours()).isCloseTo(1.5, within(1e-6));
			Activity importedRide = activityRepository.findByAthleteIdOrderByStartDate(target.getId()).get(0);
			assertThat(importedRide.getBike()).isNotNull();
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	@Test
	void newShapeRoundTripRecreatesWindowsBackfillsOnceAndDeleteAllCancelsExactly() throws IOException {
		// Real export -> import of the new #690 shape: the chain's installation window is
		// restored on the target with remapped bike ids, and the trailing pass gives it its
		// in-window rides exactly once - the duplicate-marked ride contributes to neither bike
		// nor component. Re-importing must not double anything, and deleteAll cancels both
		// counters back to zero. Mirrors the Django test_import_adds_bike_hours_and_rides twin.
		User source = newUser("cmp690-newshape-source@example.cc");
		User target = newUser("cmp690-newshape-target@example.cc");

		Bike bike = new Bike();
		bike.setAthlete(source);
		bike.setName("Newshape roundtrip bike");
		bike.setKind(BikeKind.ROAD);
		bike = bikeRepository.save(bike);

		Component chain = new Component();
		chain.setAthlete(source);
		chain.setType("chain");
		chain.setName("Newshape chain");
		chain = componentRepository.save(chain);
		ComponentInstallation window = new ComponentInstallation();
		window.setComponent(chain);
		window.setBike(bike);
		window.setInstalledOn(LocalDate.of(2026, 1, 1)); // predates both rides
		installationRepository.save(window);

		Activity primary = new Activity();
		primary.setAthlete(source);
		primary.setSport(Sport.BIKE);
		primary.setName("Newshape primary");
		primary.setStartDate(Instant.parse("2026-01-02T07:00:00Z"));
		primary.setDistanceKm(40.0);
		primary.setMovingTime(4200);
		primary.setElapsedSeconds(4200);
		primary.setBike(bike); // import/deleteAll shape: bike set at creation
		primary = activityRepository.save(primary);

		Activity duplicate = new Activity();
		duplicate.setAthlete(source);
		duplicate.setSport(Sport.BIKE);
		duplicate.setName("Newshape duplicate");
		duplicate.setStartDate(Instant.parse("2026-01-02T08:00:00Z"));
		duplicate.setDistanceKm(41.0);
		duplicate.setMovingTime(4500);
		duplicate.setElapsedSeconds(4500);
		duplicate.setBike(bike);
		duplicate.setPrimaryActivity(primary); // already marked when exported
		activityRepository.save(duplicate);

		Path file = Files.createTempFile("cmp690-newshape", ".json.gz");
		try {
			try (JsonGenerator generator = jsonMapper.createGenerator(
					new GZIPOutputStream(new BufferedOutputStream(Files.newOutputStream(file))), JsonEncoding.UTF8)) {
				exportWriter.write(source.getId(), null, generator);
			}

			ImportCounts counts = importReader.read(target.getId(), file);

			assertThat(counts.componentsImported()).isEqualTo(1);
			assertThat(counts.activitiesImported()).isEqualTo(2);

			List<Activity> imported = activityRepository.findByAthleteIdOrderByStartDate(target.getId());
			Activity importedDuplicate = imported.stream().filter(a -> a.getName().equals("Newshape duplicate"))
					.findFirst().orElseThrow();
			assertThat(importedDuplicate.getPrimaryActivity()).isNotNull(); // deferred link applied

			Bike importedBike = bikeRepository.findByAthleteIdOrderByIdDesc(target.getId()).get(0);
			assertThat(importedBike.getRides()).isEqualTo(1); // only the visible primary
			assertThat(importedBike.getHours()).isCloseTo(1.17, within(1e-6));

			Component targetChain = componentRepository.findByAthleteIdOrderByIdDesc(target.getId()).get(0);
			assertThat(targetChain.getType()).isEqualTo("chain");
			List<ComponentInstallation> windows =
					installationRepository.findByComponentIdOrderByInstalledOnAsc(targetChain.getId());
			assertThat(windows).hasSize(1);
			assertThat(windows.get(0).getInstalledOn()).isEqualTo(LocalDate.of(2026, 1, 1)); // window restored
			assertThat(windows.get(0).getRemovedOn()).isNull();
			assertThat(windows.get(0).getBike().getId()).isEqualTo(importedBike.getId()); // remapped bike

			// Backfilled exactly the visible ride's contributions (40 km, 4200 s, one ride).
			assertThat(targetChain.getKm()).isEqualTo(40);
			assertThat(targetChain.getHours()).isCloseTo(1.17, within(1e-6));
			assertThat(targetChain.getRides()).isEqualTo(1);

			activityService.deleteAllActivities(target.getId());

			Component afterDelete = componentRepository.findById(targetChain.getId()).orElseThrow();
			assertThat(afterDelete.getKm()).isZero();
			assertThat(afterDelete.getHours()).isCloseTo(0.0, within(1e-6));
			assertThat(afterDelete.getRides()).isZero(); // the backout cancels the import exactly
			Bike bikeAfter = bikeRepository.findById(importedBike.getId()).orElseThrow();
			assertThat(bikeAfter.getRides()).isZero();
			assertThat(bikeAfter.getHours()).isCloseTo(0.0, within(1e-6));
		}
		finally {
			Files.deleteIfExists(file);
		}
	}

	/** One minimal ActivityExportEntry - enough of ActivityResponse for the import to build a
	 * linked bike ride (the dedup-relevant fields plus the arrays the reader iterates). The
	 * keys here must cover every ActivityResponse component that is NOT a nullable wrapper:
	 * the record's primitive components reject absent/null JSON values on readValueAs, and
	 * environment/distance_source/source/device land on NOT NULL columns via buildActivity's
	 * verbatim setters. A real file gets all of this for free from writePOJO. */
	private void writeManualBikeActivity(JsonGenerator generator, String id, String name, String startDate,
			double distanceKm, int movingTime, String bikeId) {
		generator.writeStartObject();
		generator.writeObjectPropertyStart("activity");
		generator.writeStringProperty("id", id);
		generator.writeStringProperty("sport", "bike");
		generator.writeStringProperty("environment", "outdoor");
		generator.writeBooleanProperty("has_gps", true);
		generator.writeStringProperty("name", name);
		generator.writeStringProperty("start_date", startDate);
		generator.writeStringProperty("source", "manual");
		generator.writeStringProperty("device", "test-rig");
		generator.writeStringProperty("training_effect_label", "");
		generator.writeNumberProperty("moving_time", movingTime);
		generator.writeNumberProperty("distance_km", distanceKm);
		generator.writeStringProperty("distance_source", "gps");
		generator.writeNumberProperty("tss", 0);
		generator.writeBooleanProperty("decoupling_qualified", false);
		generator.writeBooleanProperty("decoupling_warm", false);
		generator.writeBooleanProperty("decoupling_hot", false);
		generator.writeStringProperty("bike_id", bikeId);
		generator.writeArrayPropertyStart("tags");
		generator.writeEndArray();
		generator.writeArrayPropertyStart("durability");
		generator.writeEndArray();
		generator.writeEndObject(); // closes "activity"
		generator.writeArrayPropertyStart("laps");
		generator.writeEndArray();
		generator.writeObjectPropertyStart("streams");
		generator.writeStringProperty("resolution", "1.0");
		generator.writeObjectPropertyStart("fields");
		generator.writeArrayPropertyStart("time");
		generator.writeEndArray();
		generator.writeEndObject(); // closes "fields"
		generator.writeEndObject(); // closes "streams"
		generator.writeEndObject(); // closes the entry
	}
}
