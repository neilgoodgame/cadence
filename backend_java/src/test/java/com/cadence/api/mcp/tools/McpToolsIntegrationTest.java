package com.cadence.api.mcp.tools;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.BestEffort;
import com.cadence.api.activities.BestEffortKind;
import com.cadence.api.activities.BestEffortRepository;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.activities.Tag;
import com.cadence.api.activities.TagOrigin;
import com.cadence.api.activities.TagRepository;
import com.cadence.api.activities.dto.ActivitySplitsResponse;
import com.cadence.api.athletes.AcceptedThresholdCandidate;
import com.cadence.api.athletes.AcceptedThresholdCandidateRepository;
import com.cadence.api.athletes.BikePowerSource;
import com.cadence.api.athletes.FitnessPoint;
import com.cadence.api.athletes.FtpCalculationMethod;
import com.cadence.api.athletes.OverlapHandling;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryCalculator.CandidateStatus;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.dto.ThresholdSummaryEntry;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ForbiddenException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.gear.Shoe;
import com.cadence.api.gear.ShoeModel;
import com.cadence.api.gear.ShoeModelRepository;
import com.cadence.api.gear.ShoeModelVersion;
import com.cadence.api.gear.ShoeModelVersionRepository;
import com.cadence.api.gear.ShoeRepository;
import com.cadence.api.gear.dto.BikeResponse;
import com.cadence.api.gear.dto.ShoeCatalogEntryResponse;
import com.cadence.api.gear.dto.ShoeResponse;
import com.cadence.api.mcp.dto.McpAthleteProfile;
import com.cadence.api.mcp.dto.McpCustomSplitStepInput;
import com.cadence.api.mcp.dto.McpWorkoutLeafStep;
import com.cadence.api.mcp.dto.McpWorkoutStepInput;
import com.cadence.api.mcp.tools.activities.ActivityReadTools;
import com.cadence.api.mcp.tools.athletes.AthleteProfileTools;
import com.cadence.api.mcp.tools.athletes.AthleteProfileWriteTools;
import com.cadence.api.mcp.tools.athletes.FitnessTrendTools;
import com.cadence.api.mcp.tools.gear.GearReadTools;
import com.cadence.api.mcp.tools.gear.GearWriteTools;
import com.cadence.api.mcp.tools.races.RaceTools;
import com.cadence.api.mcp.tools.scheduling.ScheduledWorkoutWriteTools;
import com.cadence.api.mcp.tools.workouts.WorkoutReadTools;
import com.cadence.api.mcp.tools.workouts.WorkoutWriteTools;
import com.cadence.api.races.Race;
import com.cadence.api.races.RaceRepository;
import com.cadence.api.races.dto.RaceResponse;
import com.cadence.api.races.dto.SplitsResponse;
import com.cadence.api.scheduling.dto.ScheduledWorkoutResponse;
import com.cadence.api.security.AuthContext;
import com.cadence.api.security.AuthContextHolder;
import com.cadence.api.sharing.ShareRole;
import com.cadence.api.sharing.ShareStatus;
import com.cadence.api.sharing.UserRelationship;
import com.cadence.api.sharing.UserRelationshipRepository;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.workouts.TargetStyle;
import com.cadence.api.workouts.Workout;
import com.cadence.api.workouts.WorkoutRepository;
import com.cadence.api.workouts.WorkoutTag;
import com.cadence.api.workouts.WorkoutTagRepository;
import com.cadence.api.workouts.dto.WorkoutMatchComparisonResponse;
import com.cadence.api.workouts.dto.WorkoutResponse;
import com.cadence.api.workouts.dto.WorkoutTagAttachResponse;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/**
 * Covers what the live manual verification during development already proved works end-to-end
 * through the real {@code /mcp} transport, but as a durable regression guard: tool outputs
 * persist correctly, {@link com.cadence.api.mcp.dispatch.McpToolAuthorizer} actually rejects a
 * missing scope, and cross-athlete access is still rejected through the MCP path exactly as it
 * is through REST (see {@code WorkoutLibraryIntegrationTest.folderFromAnotherAthleteCannotBeAssigned}
 * for the REST-side equivalent this mirrors).
 */
class McpToolsIntegrationTest extends IntegrationTest {

	@Autowired
	private WorkoutWriteTools workoutWriteTools;

	@Autowired
	private WorkoutReadTools workoutReadTools;

	@Autowired
	private ScheduledWorkoutWriteTools scheduledWorkoutWriteTools;

	@Autowired
	private AthleteProfileTools athleteProfileTools;

	@Autowired
	private AthleteProfileWriteTools athleteProfileWriteTools;

	@Autowired
	private FitnessTrendTools fitnessTrendTools;

	@Autowired
	private com.cadence.api.mcp.tools.athletes.BestEffortTools bestEffortTools;

	@Autowired
	private BestEffortRepository bestEffortRepository;

	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;

	@Autowired
	private com.cadence.api.athletes.ThresholdHistoryService thresholdHistoryService;

	@Autowired
	private AcceptedThresholdCandidateRepository acceptedThresholdCandidateRepository;

	@Autowired
	private WorkoutRepository workoutRepository;

	@Autowired
	private WorkoutTagRepository workoutTagRepository;

	@Autowired
	private TagRepository tagRepository;

	@Autowired
	private ActivityRepository activityRepository;

	@Autowired
	private ActivityReadTools activityReadTools;

	@Autowired
	private RaceTools raceTools;

	@Autowired
	private RecordRepository recordRepository;

	@Autowired
	private RaceRepository raceRepository;

	@Autowired
	private UserRepository userRepository;

	@Autowired
	private UserRelationshipRepository userRelationshipRepository;

	@Autowired
	private GearReadTools gearReadTools;

	@Autowired
	private GearWriteTools gearWriteTools;

	@Autowired
	private BikeRepository bikeRepository;

	@Autowired
	private ShoeRepository shoeRepository;

	@Autowired
	private ShoeModelRepository shoeModelRepository;

	@Autowired
	private ShoeModelVersionRepository shoeModelVersionRepository;

	@AfterEach
	void clearAuthContext() {
		AuthContextHolder.clear();
	}

	private User saveAthlete(String email) {
		User athlete = new User();
		athlete.setEmail(email);
		athlete.setName("Test Athlete");
		athlete.setPassword("irrelevant-for-this-test");
		return userRepository.save(athlete);
	}

	private void authAs(String userId, String... scopes) {
		AuthContextHolder.set(AuthContext.self(userId, Set.of(scopes), AuthContext.CredentialKind.OAUTH2));
	}

	private ShoeModelVersion saveShoeModelVersion(String manufacturer, String model, String version) {
		ShoeModel shoeModel = new ShoeModel();
		shoeModel.setManufacturer(manufacturer);
		shoeModel.setModel(model);
		shoeModelRepository.save(shoeModel);
		ShoeModelVersion smv = new ShoeModelVersion();
		smv.setShoeModel(shoeModel);
		smv.setVersion(version);
		return shoeModelVersionRepository.save(smv);
	}

	@Test
	void createWorkoutPersistsWithCorrectDurationAndUnrolledRepeats() {
		User athlete = saveAthlete("mcp-create-workout@example.cc");
		authAs(athlete.getId(), "workouts:write");

		List<McpWorkoutLeafStep> repeatChildren = List.of(
				new McpWorkoutLeafStep("block", "time", 180, null, "power", 105.0, 105.0, null, null),
				new McpWorkoutLeafStep("rec", "time", 120, null, "power", 55.0, 55.0, null, null));
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "power", 50.0, 50.0, null, null, null, null),
				new McpWorkoutStepInput("repeat", null, null, null, null, null, null, 3, null, repeatChildren, null),
				new McpWorkoutStepInput("cool", "time", 300, null, "power", 45.0, 45.0, null, null, null, null));

		WorkoutResponse response = workoutWriteTools.createWorkout("MCP Test", "bike", steps, null);

		assertThat(response.duration()).isEqualTo(600 + 3 * (180 + 120) + 300);
		Workout persisted = workoutRepository.findById(response.id()).orElseThrow();
		assertThat(persisted.getCreatedBy().getId()).isEqualTo(athlete.getId());
		// warmup + 3x(block+rec) + cool = 8 leaf points, matching the flattened/unrolled chart preview.
		assertThat(persisted.getChartPreview()).hasSize(8);
	}

	@Test
	void createWorkoutParsesDistanceUnitsIntoMeters() {
		User athlete = saveAthlete("mcp-create-workout-distance@example.cc");
		authAs(athlete.getId(), "workouts:write", "activities:read");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("block", "distance", null, "400m", "pace", 100.0, 100.0, null, null, null, null),
				new McpWorkoutStepInput("block", "distance", null, "5km", "pace", 100.0, 100.0, null, null, null, null),
				new McpWorkoutStepInput("block", "distance", null, "3.1mi", "pace", 100.0, 100.0, null, null, null, null));

		WorkoutResponse response = workoutWriteTools.createWorkout("Distance units", "run", steps, null);

		var persistedSteps = workoutReadTools.getWorkout(response.id()).steps();
		assertThat(persistedSteps.get(0).distance()).isEqualTo(400);
		assertThat(persistedSteps.get(1).distance()).isEqualTo(5000);
		assertThat(persistedSteps.get(2).distance()).isEqualTo(4989); // 3.1 * 1609.344, rounded
	}

	@Test
	void createWorkoutRejectsATargetStyleThatIsNotAnExactWireValue() {
		User athlete = saveAthlete("mcp-create-workout-style-case@example.cc");
		authAs(athlete.getId(), "workouts:write");

		for (String style : List.of("Ramp", "RAMP", " range ", "  ")) {
			List<McpWorkoutStepInput> steps = List.of(
					new McpWorkoutStepInput("block", "time", 60, null, "power", 90.0, 100.0, null, null, null, style));

			assertThatThrownBy(() -> workoutWriteTools.createWorkout("Bad style", "bike", steps, null))
					.isInstanceOf(ValidationException.class);
		}
	}

	@Test
	void replacingStepsKeepsAnOmittedStyleOfUnchangedSteps() {
		User athlete = saveAthlete("mcp-update-workout-style@example.cc");
		authAs(athlete.getId(), "workouts:write", "activities:read");
		WorkoutResponse created = workoutWriteTools.createWorkout("Ramps", "bike",
				List.of(styleStep(90, 100, "ramp"), styleStep(60, 70, null)), null);

		workoutWriteTools.updateWorkout(created.id(), null,
				List.of(styleStep(60, 70, null), styleStep(90, 100, null), styleStep(90, 105, null)), null);

		assertThat(workoutReadTools.getWorkout(created.id()).steps())
				.extracting(step -> step.targetStyle())
				.containsExactly(TargetStyle.RANGE, TargetStyle.RAMP, TargetStyle.RANGE);
	}

	private static McpWorkoutStepInput styleStep(double low, double high, String style) {
		return new McpWorkoutStepInput("block", "time", 60, null, "power", low, high, null, null, null, style);
	}

	@Test
	void createWorkoutRejectsADistanceWithNoUnit() {
		User athlete = saveAthlete("mcp-create-workout-distance-nounit@example.cc");
		authAs(athlete.getId(), "workouts:write");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("block", "distance", null, "400", "pace", 100.0, 100.0, null, null, null, null));

		assertThatThrownBy(() -> workoutWriteTools.createWorkout("Bad", "run", steps, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void createWorkoutRejectsAnInvalidTargetType() {
		User athlete = saveAthlete("mcp-create-workout-invalid@example.cc");
		authAs(athlete.getId(), "workouts:write");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "nonsense", 50.0, 50.0, null, null, null, null));

		assertThatThrownBy(() -> workoutWriteTools.createWorkout("Bad", "bike", steps, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void createWorkoutRejectsAFractionPassedInsteadOfAPercentage() {
		User athlete = saveAthlete("mcp-create-workout-fraction@example.cc");
		authAs(athlete.getId(), "workouts:write");

		// The exact mistake seen live: 0.65 instead of 65 for 65% of threshold.
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "power", 0.65, 0.75, null, null, null, null));

		assertThatThrownBy(() -> workoutWriteTools.createWorkout("Bad", "bike", steps, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void createWorkoutRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-create-workout-noscope@example.cc");
		authAs(athlete.getId()); // no scopes granted at all

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "power", 50.0, 50.0, null, null, null, null));

		assertThatThrownBy(() -> workoutWriteTools.createWorkout("Should Not Persist", "bike", steps, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void updateWorkoutNameOnlyLeavesStepsAndTagsUntouched() {
		User athlete = saveAthlete("mcp-update-workout@example.cc");
		authAs(athlete.getId(), "workouts:write", "activities:read");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Original Name", "bike", steps, List.of("a"));

		WorkoutResponse updated = workoutWriteTools.updateWorkout(created.id(), "Renamed", null, null);

		assertThat(updated.name()).isEqualTo("Renamed");
		assertThat(updated.tags()).containsExactly("a");
		assertThat(workoutReadTools.getWorkout(created.id()).steps()).hasSize(1);
	}

	@Test
	void updateWorkoutStepsReplacesTreeAndRecomputesDuration() {
		User athlete = saveAthlete("mcp-update-workout-steps@example.cc");
		authAs(athlete.getId(), "workouts:write");

		List<McpWorkoutStepInput> originalSteps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("To Edit", "bike", originalSteps, null);

		List<McpWorkoutStepInput> newSteps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "power", 50.0, 50.0, null, null, null, null),
				new McpWorkoutStepInput("cool", "time", 300, null, "power", 45.0, 45.0, null, null, null, null));
		WorkoutResponse updated = workoutWriteTools.updateWorkout(created.id(), null, newSteps, null);

		assertThat(updated.duration()).isEqualTo(900);
	}

	@Test
	void updateWorkoutRejectsAFractionPassedInsteadOfAPercentage() {
		User athlete = saveAthlete("mcp-update-workout-fraction@example.cc");
		authAs(athlete.getId(), "workouts:write");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("To Edit", "bike", steps, null);

		List<McpWorkoutStepInput> badSteps = List.of(
				new McpWorkoutStepInput("warmup", "time", 600, null, "power", 0.65, 0.75, null, null, null, null));

		assertThatThrownBy(() -> workoutWriteTools.updateWorkout(created.id(), null, badSteps, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void updateWorkoutRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-update-workout-noscope@example.cc");
		authAs(athlete.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("To Edit", "bike", steps, null);

		authAs(athlete.getId()); // no scopes granted at all
		assertThatThrownBy(() -> workoutWriteTools.updateWorkout(created.id(), "Renamed", null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void updateWorkoutRejectsAnotherAthletesWorkout() {
		User owner = saveAthlete("mcp-update-workout-owner@example.cc");
		authAs(owner.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Owner's workout", "bike", steps, null);

		User outsider = saveAthlete("mcp-update-workout-outsider@example.cc");
		authAs(outsider.getId(), "workouts:write");
		assertThatThrownBy(() -> workoutWriteTools.updateWorkout(created.id(), "Hijacked", null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void deleteWorkoutRemovesIt() {
		User athlete = saveAthlete("mcp-delete-workout@example.cc");
		authAs(athlete.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Doomed", "bike", steps, null);

		workoutWriteTools.deleteWorkout(created.id());

		assertThat(workoutRepository.findById(created.id())).isEmpty();
	}

	@Test
	void deleteWorkoutRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-delete-workout-noscope@example.cc");
		authAs(athlete.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Should Survive", "bike", steps, null);

		authAs(athlete.getId()); // no scopes granted at all
		assertThatThrownBy(() -> workoutWriteTools.deleteWorkout(created.id())).isInstanceOf(ForbiddenException.class);
		assertThat(workoutRepository.findById(created.id())).isPresent();
	}

	@Test
	void tagWorkoutAttachesANewTag() {
		User athlete = saveAthlete("mcp-tag-workout@example.cc");
		authAs(athlete.getId(), "workouts:write", "activities:read");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Long Run", "run", steps, null);

		WorkoutTagAttachResponse result = workoutWriteTools.tagWorkout(created.id(), "Key session");

		assertThat(result.workoutId()).isEqualTo(created.id());
		assertThat(result.tag().name()).isEqualTo("Key session");
		assertThat(workoutReadTools.getWorkout(created.id()).workout().tags()).containsExactly("Key session");
	}

	@Test
	void tagWorkoutSharesTheActivityTagCatalog() {
		User athlete = saveAthlete("mcp-tag-workout-shared@example.cc");
		authAs(athlete.getId(), "workouts:write");
		Tag existing = new Tag();
		existing.setAthlete(athlete);
		existing.setName("Key session");
		existing.setOrigin(TagOrigin.MANUAL);
		existing = tagRepository.save(existing);
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Long Run", "run", steps, null);

		WorkoutTagAttachResponse result = workoutWriteTools.tagWorkout(created.id(), "Key session");

		assertThat(result.tag().id()).isEqualTo(existing.getId());
	}

	@Test
	void tagWorkoutRejectsAnOutsider() {
		User owner = saveAthlete("mcp-tag-workout-owner@example.cc");
		authAs(owner.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Owner's workout", "bike", steps, null);

		User outsider = saveAthlete("mcp-tag-workout-outsider@example.cc");
		authAs(outsider.getId(), "workouts:write");
		assertThatThrownBy(() -> workoutWriteTools.tagWorkout(created.id(), "Key session"))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void untagWorkoutRemovesIt() {
		User athlete = saveAthlete("mcp-untag-workout@example.cc");
		authAs(athlete.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Long Run", "run", steps, null);
		WorkoutTagAttachResponse tagged = workoutWriteTools.tagWorkout(created.id(), "Key session");

		WorkoutResponse result = workoutWriteTools.untagWorkout(created.id(), tagged.tag().id());

		assertThat(result.tags()).isEmpty();
	}

	@Test
	void untagWorkoutRejectsAnAutoAppliedTag() {
		User athlete = saveAthlete("mcp-untag-workout-auto@example.cc");
		authAs(athlete.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Long Run", "run", steps, null);
		Tag newTag = new Tag();
		newTag.setAthlete(athlete);
		newTag.setName("Auto-matched");
		newTag.setOrigin(TagOrigin.AUTO);
		Tag autoTag = tagRepository.save(newTag);
		WorkoutTag link = new WorkoutTag();
		link.setWorkout(workoutRepository.findById(created.id()).orElseThrow());
		link.setTag(autoTag);
		workoutTagRepository.save(link);

		assertThatThrownBy(() -> workoutWriteTools.untagWorkout(created.id(), autoTag.getId()))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void deleteWorkoutRejectsAnotherAthletesWorkout() {
		User owner = saveAthlete("mcp-delete-workout-owner@example.cc");
		authAs(owner.getId(), "workouts:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse created = workoutWriteTools.createWorkout("Owner's workout", "bike", steps, null);

		User outsider = saveAthlete("mcp-delete-workout-outsider@example.cc");
		authAs(outsider.getId(), "workouts:write");
		assertThatThrownBy(() -> workoutWriteTools.deleteWorkout(created.id())).isInstanceOf(ForbiddenException.class);
		assertThat(workoutRepository.findById(created.id())).isPresent();
	}

	@Test
	void scheduleWorkoutPersists() {
		User athlete = saveAthlete("mcp-schedule@example.cc");
		authAs(athlete.getId(), "workouts:write", "calendar:write");

		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("To Schedule", "bike", steps, null);

		ScheduledWorkoutResponse scheduled = scheduledWorkoutWriteTools.scheduleWorkout(
				workout.id(), LocalDate.of(2026, 9, 1), "am", "Race sim");

		assertThat(scheduled.workoutId()).isEqualTo(workout.id());
		assertThat(scheduled.athleteId()).isEqualTo(athlete.getId());
		assertThat(scheduled.date()).isEqualTo(LocalDate.of(2026, 9, 1));
		assertThat(scheduled.notes()).isEqualTo("Race sim");
	}

	// Regression test for a real bug found live: Claude.ai's MCP connector reported having no way
	// to move a scheduled workout, so a requested "swap two dates" left duplicate entries instead
	// of a clean move - see move_workout's Javadoc.
	@Test
	void moveWorkoutChangesTheDateOfAnExistingEntryInPlace() {
		User athlete = saveAthlete("mcp-move@example.cc");
		authAs(athlete.getId(), "workouts:write", "calendar:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("To Move", "bike", steps, null);
		ScheduledWorkoutResponse scheduled = scheduledWorkoutWriteTools.scheduleWorkout(
				workout.id(), LocalDate.of(2026, 9, 6), "am", null);

		ScheduledWorkoutResponse moved = scheduledWorkoutWriteTools.moveWorkout(
				scheduled.id(), LocalDate.of(2026, 9, 13), "pm", null);

		assertThat(moved.id()).isEqualTo(scheduled.id());
		assertThat(moved.date()).isEqualTo(LocalDate.of(2026, 9, 13));
		assertThat(moved.timeOfDay().name()).isEqualToIgnoringCase("pm");
	}

	// Follow-up to the move_workout fix above: also lets a caller attach a note to an entry
	// without needing to touch its date, e.g. adding context to an existing swap.
	@Test
	void moveWorkoutCanUpdateJustTheNotes() {
		User athlete = saveAthlete("mcp-move-notes@example.cc");
		authAs(athlete.getId(), "workouts:write", "calendar:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("To Annotate", "bike", steps, null);
		ScheduledWorkoutResponse scheduled = scheduledWorkoutWriteTools.scheduleWorkout(
				workout.id(), LocalDate.of(2026, 9, 6), "am", null);

		ScheduledWorkoutResponse annotated = scheduledWorkoutWriteTools.moveWorkout(
				scheduled.id(), null, null, "Swap if it rains");

		assertThat(annotated.date()).isEqualTo(LocalDate.of(2026, 9, 6));
		assertThat(annotated.notes()).isEqualTo("Swap if it rains");
	}

	@Test
	void unscheduleWorkoutRemovesTheEntry() {
		User athlete = saveAthlete("mcp-unschedule@example.cc");
		authAs(athlete.getId(), "workouts:write", "calendar:write");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("To Unschedule", "bike", steps, null);
		ScheduledWorkoutResponse scheduled = scheduledWorkoutWriteTools.scheduleWorkout(
				workout.id(), LocalDate.of(2026, 9, 6), "am", null);

		var result = scheduledWorkoutWriteTools.unscheduleWorkout(scheduled.id());

		assertThat(result.get("deleted")).isEqualTo(true);
		assertThatThrownBy(() -> scheduledWorkoutWriteTools.moveWorkout(scheduled.id(), LocalDate.of(2026, 9, 7), null, null))
				.isInstanceOf(com.cadence.api.common.error.NotFoundException.class);
	}

	@Test
	void getWorkoutFromAnotherAthleteIsRejected() {
		User owner = saveAthlete("mcp-workout-owner@example.cc");
		authAs(owner.getId(), "workouts:write", "activities:read");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("Owner's workout", "bike", steps, null);

		User outsider = saveAthlete("mcp-workout-outsider@example.cc");
		authAs(outsider.getId(), "activities:read");

		assertThatThrownBy(() -> workoutReadTools.getWorkout(workout.id())).isInstanceOf(ForbiddenException.class);
	}

	@Test
	void getWorkoutMatchesReturnsComparisonDataForEachMatchedActivity() {
		User athlete = saveAthlete("mcp-workout-matches@example.cc");
		authAs(athlete.getId(), "workouts:write", "activities:read");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("Matched workout", "bike", steps, null);
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Ride");
		activity.setStartDate(Instant.now());
		activity.setMovingTime(1200);
		activity.setDistanceKm(35.0);
		activity.setAvgPower(210);
		activity.setAvgHr(140);
		activity.setTss(33);
		activity.setWorkout(workoutRepository.findById(workout.id()).orElseThrow());
		activityRepository.save(activity);

		List<WorkoutMatchComparisonResponse> matches = workoutReadTools.getWorkoutMatches(workout.id());

		assertThat(matches).hasSize(1);
		WorkoutMatchComparisonResponse row = matches.get(0);
		assertThat(row.activityId()).isEqualTo(activity.getId());
		assertThat(row.ef()).isCloseTo(210.0 / 140, org.assertj.core.data.Offset.offset(0.001));
	}

	@Test
	void getWorkoutMatchesFromAnotherAthleteIsRejected() {
		User owner = saveAthlete("mcp-workout-matches-owner@example.cc");
		authAs(owner.getId(), "workouts:write", "activities:read");
		List<McpWorkoutStepInput> steps = List.of(
				new McpWorkoutStepInput("warmup", "time", 300, null, "power", 50.0, 50.0, null, null, null, null));
		WorkoutResponse workout = workoutWriteTools.createWorkout("Owner's workout", "bike", steps, null);

		User outsider = saveAthlete("mcp-workout-matches-outsider@example.cc");
		authAs(outsider.getId(), "activities:read");

		assertThatThrownBy(() -> workoutReadTools.getWorkoutMatches(workout.id())).isInstanceOf(ForbiddenException.class);
	}

	@Test
	void getMeReturnsTheCallersOwnProfile() {
		User athlete = saveAthlete("mcp-get-me@example.cc");
		athlete.setFtp(250);
		userRepository.save(athlete);
		authAs(athlete.getId(), "activities:read");

		McpAthleteProfile profile = athleteProfileTools.getMe();

		assertThat(profile.id()).isEqualTo(athlete.getId());
		assertThat(profile.ftp()).isEqualTo(250);
	}

	@Test
	void getMeForADelegatedCoachReturnsTheAthletesProfileNotTheCoachsOwn() {
		User athlete = saveAthlete("mcp-get-me-athlete@example.cc");
		athlete.setFtp(250);
		userRepository.save(athlete);
		User coach = saveAthlete("mcp-get-me-coach@example.cc");
		UserRelationship relationship = new UserRelationship();
		relationship.setOwner(athlete);
		relationship.setGrantee(coach);
		relationship.setRole(ShareRole.COACH);
		relationship.setStatus(ShareStatus.ACTIVE);
		userRelationshipRepository.save(relationship);
		AuthContextHolder.set(
				new AuthContext(coach.getId(), athlete.getId(), Set.of("activities:read"), AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));

		McpAthleteProfile profile = athleteProfileTools.getMe();

		assertThat(profile.id()).isEqualTo(athlete.getId());
		assertThat(profile.ftp()).isEqualTo(250);
	}

	@Test
	void setAthleteThresholdsAsSelfRecordsSetByAsTheAthlete() {
		User athlete = saveAthlete("mcp-set-thresholds-self@example.cc");
		authAs(athlete.getId(), "activities:read", "activities:write");

		var result = athleteProfileWriteTools.setAthleteThresholds(280, null, null, null, null, null);
		var ftp = (ThresholdSummaryEntry) result.get("ftp");

		assertThat(ftp.value()).isEqualTo(280);
		assertThat(ftp.setByUserId()).isEqualTo(athlete.getId());
		assertThat(ftp.sourceActivityId()).isNull();
	}

	@Test
	void setAthleteThresholdsAsADelegatedCoachRecordsSetByAsTheCoach() {
		User athlete = saveAthlete("mcp-set-thresholds-athlete@example.cc");
		User coach = saveAthlete("mcp-set-thresholds-coach@example.cc");
		UserRelationship relationship = new UserRelationship();
		relationship.setOwner(athlete);
		relationship.setGrantee(coach);
		relationship.setRole(ShareRole.COACH);
		relationship.setStatus(ShareStatus.ACTIVE);
		userRelationshipRepository.save(relationship);
		AuthContextHolder.set(new AuthContext(coach.getId(), athlete.getId(),
				Set.of("activities:read", "activities:write"), AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));

		var result = athleteProfileWriteTools.setAthleteThresholds(280, null, null, null, null, null);
		var ftp = (ThresholdSummaryEntry) result.get("ftp");

		assertThat(ftp.setByUserId()).isEqualTo(coach.getId());
		assertThat(ftp.setByUserId()).isNotEqualTo(athlete.getId());
	}

	@Test
	void setAthleteThresholdsAsAViewerIsForbidden() {
		User athlete = saveAthlete("mcp-set-thresholds-viewer-athlete@example.cc");
		User viewer = saveAthlete("mcp-set-thresholds-viewer@example.cc");
		UserRelationship relationship = new UserRelationship();
		relationship.setOwner(athlete);
		relationship.setGrantee(viewer);
		relationship.setRole(ShareRole.VIEWER);
		relationship.setStatus(ShareStatus.ACTIVE);
		userRelationshipRepository.save(relationship);
		AuthContextHolder.set(new AuthContext(viewer.getId(), athlete.getId(),
				Set.of("activities:read", "activities:write"), AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));

		assertThatThrownBy(() -> athleteProfileWriteTools.setAthleteThresholds(280, null, null, null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void setAthleteThresholdsWithNoFieldsIsRejected() {
		User athlete = saveAthlete("mcp-set-thresholds-empty@example.cc");
		authAs(athlete.getId(), "activities:read", "activities:write");

		assertThatThrownBy(() -> athleteProfileWriteTools.setAthleteThresholds(null, null, null, null, null, null))
				.isInstanceOf(ValidationException.class);
	}

	private Activity newBikeActivity(User athlete, String name, Instant startDate, int power, int durationSeconds) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName(name);
		activity.setStartDate(startDate);
		activity.setMovingTime(durationSeconds);
		activityRepository.save(activity);
		for (int t = 0; t < durationSeconds; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), startDate.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(power);
			recordRepository.save(record);
		}
		return activity;
	}

	@Test
	void listThresholdHistoryReturnsTheFullLedgerMostRecentFirst() {
		User athlete = saveAthlete("mcp-threshold-history@example.cc");
		ThresholdHistory older = new ThresholdHistory();
		older.setAthlete(athlete);
		older.setField(ThresholdField.FTP);
		older.setValueNumeric(250);
		older.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		older.setCurrentFrom(LocalDate.of(2026, 1, 1));
		older.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(older);
		ThresholdHistory newer = new ThresholdHistory();
		newer.setAthlete(athlete);
		newer.setField(ThresholdField.FTP);
		newer.setValueNumeric(260);
		newer.setEffectiveFrom(LocalDate.of(2026, 2, 1));
		newer.setCurrentFrom(LocalDate.of(2026, 2, 1));
		newer.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(newer);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdHistory("ftp", null, null);

		assertThat(result).hasSize(2);
		assertThat(result.get(0).value()).isEqualTo(260);
		assertThat(result.get(0).effectiveFrom()).isEqualTo(LocalDate.of(2026, 2, 1));
		assertThat(result.get(1).value()).isEqualTo(250);
	}

	@Test
	void listThresholdHistoryFiltersByDateRange() {
		User athlete = saveAthlete("mcp-threshold-history-range@example.cc");
		ThresholdHistory outOfRange = new ThresholdHistory();
		outOfRange.setAthlete(athlete);
		outOfRange.setField(ThresholdField.FTP);
		outOfRange.setValueNumeric(240);
		outOfRange.setEffectiveFrom(LocalDate.of(2025, 1, 1));
		outOfRange.setCurrentFrom(LocalDate.of(2025, 1, 1));
		outOfRange.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(outOfRange);
		ThresholdHistory inRange = new ThresholdHistory();
		inRange.setAthlete(athlete);
		inRange.setField(ThresholdField.FTP);
		inRange.setValueNumeric(250);
		inRange.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		inRange.setCurrentFrom(LocalDate.of(2026, 1, 1));
		inRange.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(inRange);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdHistory("ftp", LocalDate.of(2025, 6, 1), LocalDate.of(2026, 6, 1));

		assertThat(result).hasSize(1);
		assertThat(result.get(0).value()).isEqualTo(250);
	}

	@Test
	void listThresholdCandidatesClassifiesEachActivity() {
		User athlete = saveAthlete("mcp-threshold-candidates@example.cc");
		athlete.setFtp(200);
		userRepository.save(athlete);
		Activity qualified = newBikeActivity(athlete, "Qualified", Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		Activity rejected = newBikeActivity(athlete, "Rejected", Instant.parse("2026-01-05T07:00:00Z"), 422, 1200);
		Activity accepted = newBikeActivity(athlete, "Accepted", Instant.parse("2026-01-10T07:00:00Z"), 422, 1200);
		AcceptedThresholdCandidate acceptedCandidate = new AcceptedThresholdCandidate();
		acceptedCandidate.setAthlete(athlete);
		acceptedCandidate.setField(ThresholdField.FTP);
		acceptedCandidate.setActivity(accepted);
		acceptedThresholdCandidateRepository.save(acceptedCandidate);
		Activity tooShort = newBikeActivity(athlete, "TooShort", Instant.parse("2026-01-15T07:00:00Z"), 230, 600);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdCandidates("ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31), null);

		var byId = result.stream().collect(java.util.stream.Collectors.toMap(
				com.cadence.api.athletes.ThresholdHistoryCalculator.CandidateStatusEntry::activityId, c -> c));
		assertThat(byId.get(qualified.getId()).status()).isEqualTo(CandidateStatus.QUALIFIED);
		assertThat(byId.get(rejected.getId()).status()).isEqualTo(CandidateStatus.REJECTED_SANITY);
		assertThat(byId.get(accepted.getId()).status()).isEqualTo(CandidateStatus.ACCEPTED);
		assertThat(byId.get(tooShort.getId()).status()).isEqualTo(CandidateStatus.TOO_SHORT);
		assertThat(byId.get(tooShort.getId()).impliedValue()).isNull();
	}

	@Test
	void listThresholdCandidatesTreatsAnActivityWithNoRecordsAsTooShort() {
		// issue #500: a missing/partial record stream (here, no records at all) must classify as
		// TOO_SHORT rather than throwing - candidateStatuses now batch-fetches records per chunk
		// of activities (see ThresholdHistoryCalculator#batchedRecordsFor) instead of one query
		// per activity, so an activity absent from that batch's result (because it has literally
		// no rows) has to fall back to an empty list, not a missing-key exception.
		User athlete = saveAthlete("mcp-threshold-candidates-empty-stream@example.cc");
		athlete.setFtp(200);
		userRepository.save(athlete);
		Activity noRecords = new Activity();
		noRecords.setAthlete(athlete);
		noRecords.setSport(Sport.BIKE);
		noRecords.setName("No stream");
		noRecords.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		noRecords.setMovingTime(1200);
		activityRepository.save(noRecords);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdCandidates("ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31), null);

		assertThat(result).hasSize(1);
		assertThat(result.get(0).status()).isEqualTo(CandidateStatus.TOO_SHORT);
		assertThat(result.get(0).impliedValue()).isNull();
	}

	@Test
	void listThresholdCandidatesClassifiesEveryActivityAcrossMultipleRecordBatches() {
		// issue #500's actual fix: candidateStatuses batches its record fetch in chunks (see
		// ThresholdHistoryCalculator#RECORD_BATCH_SIZE) instead of one query per activity, to
		// avoid record's ts-partition fanout a per-activity, no-ts-predicate query causes at
		// scale. More activities than one chunk holds, so this only passes if every activity
		// still gets its own records correctly - not just the ones in the first chunk.
		User athlete = saveAthlete("mcp-threshold-candidates-many-batches@example.cc");
		athlete.setFtp(200);
		userRepository.save(athlete);
		int activityCount = 45;
		List<Activity> activities = new ArrayList<>();
		for (int i = 0; i < activityCount; i++) {
			activities.add(newBikeActivity(athlete, "Ride " + i, Instant.parse("2026-01-01T07:00:00Z").plus(Duration.ofDays(i)), 230, 1200));
		}
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdCandidates(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1).plusDays(activityCount), null);

		var byId = result.stream().collect(java.util.stream.Collectors.toMap(
				com.cadence.api.athletes.ThresholdHistoryCalculator.CandidateStatusEntry::activityId, c -> c));
		assertThat(result).hasSize(activityCount);
		for (Activity activity : activities) {
			var entry = byId.get(activity.getId());
			assertThat(entry.status())
					.describedAs("activity %s (every activity has the same real power stream)", activity.getId())
					.isEqualTo(CandidateStatus.QUALIFIED);
			assertThat(entry.impliedValue()).isEqualTo(Math.round(0.95 * 230));
		}
	}

	@Test
	void getFitnessTrendSportFilterExcludesOtherSports() {
		User athlete = saveAthlete("mcp-fitness-trend-sport@example.cc");
		Activity bike = new Activity();
		bike.setAthlete(athlete);
		bike.setSport(Sport.BIKE);
		bike.setName("Ride");
		bike.setStartDate(Instant.now());
		bike.setTss(100);
		activityRepository.save(bike);
		Activity run = new Activity();
		run.setAthlete(athlete);
		run.setSport(Sport.RUN);
		run.setName("Run");
		run.setStartDate(Instant.now());
		run.setTss(50);
		activityRepository.save(run);
		authAs(athlete.getId(), "activities:read");
		LocalDate today = LocalDate.now();

		List<FitnessPoint> bikeOnly = fitnessTrendTools.getFitnessTrend(today, today, "bike", null, null);
		List<FitnessPoint> combined = fitnessTrendTools.getFitnessTrend(today, today, null, null, null);

		assertThat(bikeOnly.get(0).ctl()).isLessThan(combined.get(0).ctl());
	}

	@Test
	void getFitnessTrendRejectsAnUnknownSport() {
		User athlete = saveAthlete("mcp-fitness-trend-bad-sport@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> fitnessTrendTools.getFitnessTrend(null, null, "triathlon", null, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void getFitnessTrendIntensityAboveZ2IsBuiltFromAboveZ2LoadNotTss() {
		User athlete = saveAthlete("mcp-fitness-trend-above-z2@example.cc");
		saveFtpAnchor(athlete, 260, LocalDate.of(2026, 1, 1));
		LocalDate today = LocalDate.of(2026, 2, 1);
		// tss deliberately left at its default (0) - the above_z2 series must not be reading it.
		newBikeActivity(athlete, "Ride", Instant.parse("2026-02-01T07:00:00Z"), (int) Math.round(0.80 * 260), 1200);
		authAs(athlete.getId(), "activities:read");

		List<FitnessPoint> aboveZ2 = fitnessTrendTools.getFitnessTrend(today, today, null, null, "above_z2");
		List<FitnessPoint> regular = fitnessTrendTools.getFitnessTrend(today, today, null, null, null);

		assertThat(aboveZ2.get(0).ctl()).isGreaterThan(0.0);
		assertThat(regular.get(0).ctl()).isEqualTo(0.0); // tss is 0 - confirms these are two distinct series
	}

	@Test
	void getFitnessTrendRejectsAnUnknownIntensity() {
		User athlete = saveAthlete("mcp-fitness-trend-bad-intensity@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> fitnessTrendTools.getFitnessTrend(null, null, null, null, "above_z3"))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void getFitnessTrendIntensityAboveZ2RejectsANonBikeSport() {
		User athlete = saveAthlete("mcp-fitness-trend-intensity-sport@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> fitnessTrendTools.getFitnessTrend(null, null, "run", null, "above_z2"))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void getFitnessTrendIntensityAboveZ2AllowsSportBikeExplicitly() {
		User athlete = saveAthlete("mcp-fitness-trend-intensity-bike@example.cc");
		authAs(athlete.getId(), "activities:read");

		List<FitnessPoint> result = fitnessTrendTools.getFitnessTrend(null, null, "bike", null, "above_z2"); // must not throw

		assertThat(result.get(0).ctl()).isEqualTo(0.0);
	}

	@Test
	void getFitnessTrendIncludeDuplicatesCountsTheDuplicatesTssToo() {
		// Issue #498: a same-ride-twice duplicate's TSS never counts by default; includeDuplicates
		// is an ad-hoc override, e.g. to see how inflated the trend used to look before a pair
		// was resolved.
		User athlete = saveAthlete("mcp-fitness-trend-dup@example.cc");
		Activity primary = new Activity();
		primary.setAthlete(athlete);
		primary.setSport(Sport.BIKE);
		primary.setName("Primary");
		primary.setStartDate(Instant.now());
		primary.setTss(100);
		activityRepository.save(primary);
		Activity duplicate = new Activity();
		duplicate.setAthlete(athlete);
		duplicate.setSport(Sport.BIKE);
		duplicate.setName("Duplicate");
		duplicate.setStartDate(Instant.now());
		duplicate.setTss(85);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);
		authAs(athlete.getId(), "activities:read");
		LocalDate today = LocalDate.now();

		List<FitnessPoint> defaultResult = fitnessTrendTools.getFitnessTrend(today, today, null, null, null);
		List<FitnessPoint> withDup = fitnessTrendTools.getFitnessTrend(today, today, null, true, null);

		assertThat(defaultResult.get(0).ctl()).isLessThan(withDup.get(0).ctl());
	}

	@Test
	void listThresholdCandidatesIncludeDuplicatesClassifiesADuplicateMarkedActivity() {
		User athlete = saveAthlete("mcp-threshold-candidates-dup@example.cc");
		athlete.setFtp(200);
		userRepository.save(athlete);
		Activity primary = newBikeActivity(athlete, "Primary", Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		Activity duplicate = newBikeActivity(athlete, "Duplicate", Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listThresholdCandidates("ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31), null);
		assertThat(result.stream().map(com.cadence.api.athletes.ThresholdHistoryCalculator.CandidateStatusEntry::activityId))
				.doesNotContain(duplicate.getId());

		var resultWithDup = athleteProfileTools.listThresholdCandidates(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31), true);
		assertThat(resultWithDup.stream().map(com.cadence.api.athletes.ThresholdHistoryCalculator.CandidateStatusEntry::activityId))
				.contains(duplicate.getId());
	}

	@Test
	void listBestEffortsIncludeDuplicatesOverridesTheDefaultExclusion() {
		User athlete = saveAthlete("mcp-best-efforts-dup@example.cc");
		Activity primary = newBikeActivity(athlete, "Primary", Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		Activity duplicate = newBikeActivity(athlete, "Duplicate", Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);
		BestEffort effort = new BestEffort();
		effort.setAthlete(athlete);
		effort.setKind(BestEffortKind.CYCLING_POWER);
		effort.setWindow("1min");
		effort.setValue(999);
		effort.setUnit("watts");
		effort.setDate(LocalDate.of(2026, 1, 1));
		effort.setActivity(duplicate);
		bestEffortRepository.save(effort);
		authAs(athlete.getId(), "activities:read");

		var result = bestEffortTools.listBestEfforts("cycling_power", "all", null);
		assertThat(result.data()).extracting(r -> r.window()).doesNotContain("1min");

		var resultWithDup = bestEffortTools.listBestEfforts("cycling_power", "all", true);
		assertThat(resultWithDup.data()).extracting(r -> r.window()).contains("1min");
	}

	@Test
	void listBestEffortsUnknownPeriodThrows() {
		// Parity with the REST endpoint and Django's MCP tool: an unknown period is a 400, not
		// a silent all-time fallback (a typo'd period would otherwise answer with lifetime data).
		User athlete = saveAthlete("mcp-best-efforts-badperiod@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> bestEffortTools.listBestEfforts("cycling_power", "banana", null))
				.isInstanceOf(ValidationException.class)
				.hasMessage("Must be one of 4w, 3m, 16w, 1y, all.");
	}

	@Test
	void getThresholdSettingsReturnsTheAthletesSettings() {
		User athlete = saveAthlete("mcp-threshold-settings@example.cc");
		athlete.setThresholdWindowDays(60);
		athlete.setThresholdSanityPct(20);
		userRepository.save(athlete);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.getThresholdSettings();

		assertThat(result.get("threshold_window_days")).isEqualTo(60);
		assertThat(result.get("threshold_sanity_pct")).isEqualTo(20);
		assertThat(result.get("ftp_calculation_method")).isEqualTo(athlete.getFtpCalculationMethod());
		assertThat(result.get("running_power_source")).isEqualTo(athlete.getRunningPowerSource());
		assertThat(result.get("threshold_decay_enabled")).isEqualTo(false);
		assertThat(result.get("threshold_decay_tau_days")).isEqualTo(athlete.getThresholdDecayTauDays());
		assertThat(result.get("threshold_decay_min_pct")).isEqualTo(athlete.getThresholdDecayMinPct());
		assertThat(result.get("threshold_decay_max_pct")).isEqualTo(athlete.getThresholdDecayMaxPct());
	}

	// Issue #499: the MCP counterpart of editing these settings in Preferences.
	@Test
	void updateThresholdSettingsChangesOnlyTheSettingsPassed() {
		User athlete = saveAthlete("mcp-threshold-settings-update@example.cc");
		athlete.setThresholdSanityPct(20);
		userRepository.save(athlete);
		authAs(athlete.getId(), "activities:read", "activities:write");

		var result = athleteProfileWriteTools.updateThresholdSettings(90, null, "sixty_min_direct", null, "pedals",
				true, 30, null, null);

		assertThat(result.get("threshold_window_days")).isEqualTo(90);
		assertThat(result.get("bike_power_source")).isEqualTo(BikePowerSource.PEDALS);
		assertThat(result.get("ftp_calculation_method")).isEqualTo(FtpCalculationMethod.SIXTY_MIN_DIRECT);
		assertThat(result.get("threshold_decay_enabled")).isEqualTo(true);
		assertThat(result.get("threshold_decay_tau_days")).isEqualTo(30);
		assertThat(result.get("threshold_sanity_pct")).isEqualTo(20); // not passed, so unchanged
		User reloaded = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(reloaded.getThresholdWindowDays()).isEqualTo(90);
		assertThat(reloaded.getBikePowerSource()).isEqualTo(BikePowerSource.PEDALS);
		assertThat(reloaded.isThresholdDecayEnabled()).isTrue();
		assertThat(reloaded.getThresholdSanityPct()).isEqualTo(20);
	}

	@Test
	void updateThresholdSettingsRejectsInvalidValues() {
		User athlete = saveAthlete("mcp-threshold-settings-bad@example.cc");
		authAs(athlete.getId(), "activities:read", "activities:write");

		List<org.assertj.core.api.ThrowableAssert.ThrowingCallable> calls = List.of(
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, null, null, null, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(0, null, null, null, null, null, null, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(null, 101, null, null, null, null, null, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, "not-a-source", null, null, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, "not-a-method", null, null, null, null, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, null, null, 5, null, null),
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, null, null, null, 8, 4),
				// Exact lowercase wire values only, matching the Django tool (#612 review).
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, "PEDALS", null, null, null, null),
				// A valid window alongside a bad tau: nothing is applied (#612 review).
				() -> athleteProfileWriteTools.updateThresholdSettings(90, null, null, null, null, null, 5, null, null),
				// Only max passed, below the stored min (3): checked against the merged values.
				() -> athleteProfileWriteTools.updateThresholdSettings(null, null, null, null, null, null, null, null, 2));
		for (var call : calls) {
			assertThatThrownBy(call).isInstanceOf(ValidationException.class);
		}
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getThresholdWindowDays()).isEqualTo(112);
	}

	@Test
	void updateThresholdSettingsRequiresActivitiesWriteScope() {
		User athlete = saveAthlete("mcp-threshold-settings-scope@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileWriteTools.updateThresholdSettings(90, null, null, null, null, null, null,
				null, null)).isInstanceOf(ForbiddenException.class);
	}

	@Test
	void previewThresholdDecayModelsADecayedLedgerWithoutWritingAnything() {
		// Issue #487: never writes to the ledger, and uses tauDays/minPct/maxPct in place of the
		// athlete's own saved settings when given.
		User athlete = new User();
		athlete.setEmail("mcp-preview-decay@example.cc");
		athlete.setName("Preview Decay");
		athlete.setPassword("irrelevant-for-this-test");
		athlete.setThresholdWindowDays(10);
		athlete.setThresholdSanityPct(50);
		athlete.setThresholdDecayEnabled(true);
		athlete.setThresholdDecayTauDays(5);
		athlete.setThresholdDecayMinPct(3);
		athlete.setThresholdDecayMaxPct(12);
		athlete = userRepository.save(athlete);
		Instant start = Instant.parse("2026-01-01T07:00:00Z");
		Activity activity = newBikeActivity(athlete, "Ride", start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);
		athlete = userRepository.findById(athlete.getId()).orElseThrow();
		long rowsBefore = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).size();
		Integer ftpBefore = athlete.getFtp();
		authAs(athlete.getId(), "activities:read");
		LocalDate expiry = LocalDate.of(2026, 1, 1).plusDays(athlete.getThresholdWindowDays() + 1L);
		LocalDate to = expiry.plusDays(30);

		var result = athleteProfileTools.previewThresholdDecay("ftp", expiry, to, 30.0, null, null);

		assertThat(result.get("field")).isEqualTo("ftp");
		@SuppressWarnings("unchecked")
		Map<String, Object> settingsUsed = (Map<String, Object>) result.get("settings_used");
		assertThat(settingsUsed.get("tau_days")).isEqualTo(30.0);
		assertThat(settingsUsed.get("min_pct")).isEqualTo(3.0);
		assertThat(settingsUsed.get("max_pct")).isEqualTo(12.0);
		@SuppressWarnings("unchecked")
		List<Map<String, Object>> data = (List<Map<String, Object>>) result.get("data");
		assertThat(data).isNotEmpty();
		assertThat(data).anyMatch(step -> "decayed".equals(step.get("kind")));
		assertThat(result.get("value_at_to")).isEqualTo(data.get(data.size() - 1).get("value"));
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize((int) rowsBefore);
		User reloaded = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(reloaded.getFtp()).isEqualTo(ftpBefore);
	}

	@Test
	void previewThresholdDecayRejectsAnUnknownField() {
		User athlete = saveAthlete("mcp-preview-decay-field@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"not_a_field", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), null, null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void previewThresholdDecayRejectsFromAfterTo() {
		User athlete = saveAthlete("mcp-preview-decay-range@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 1, 1), null, null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void previewThresholdDecayRejectsATauDaysOverrideThatWouldBeNonsenseIfDivided() {
		User athlete = saveAthlete("mcp-preview-decay-tau-zero@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), 0.0, null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void previewThresholdDecayRejectsAnOutOfRangeTauDaysOverride() {
		User athlete = saveAthlete("mcp-preview-decay-tau-range@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), 200.0, null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void previewThresholdDecayRejectsMinPctExceedingMaxPct() {
		User athlete = saveAthlete("mcp-preview-decay-min-max@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), null, 20.0, 5.0))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void previewThresholdDecayFallsBackToTheAthletesSavedMinMaxForTheCrossCheck() {
		// The athlete's own saved minPct/maxPct (3/12) are already consistent - overriding only
		// maxPct down to 1 (below the saved minPct) must still be caught, proving the
		// cross-check uses the *effective* value, not just the two params given in this call.
		User athlete = new User();
		athlete.setEmail("mcp-preview-decay-min-max-effective@example.cc");
		athlete.setName("Preview Min Max Effective");
		athlete.setPassword("irrelevant-for-this-test");
		athlete.setThresholdDecayMinPct(3);
		athlete.setThresholdDecayMaxPct(12);
		athlete = userRepository.save(athlete);
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.previewThresholdDecay(
				"ftp", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), null, null, 1.0))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	private ThresholdHistory saveFtpAnchor(User athlete, int value, LocalDate effectiveFrom) {
		ThresholdHistory anchor = new ThresholdHistory();
		anchor.setAthlete(athlete);
		anchor.setField(ThresholdField.FTP);
		anchor.setValueNumeric(value);
		anchor.setEffectiveFrom(effectiveFrom);
		anchor.setCurrentFrom(effectiveFrom);
		anchor.setKind(ThresholdHistoryKind.MEASURED);
		return thresholdHistoryRepository.save(anchor);
	}

	@Test
	void listActivityAboveZ2LoadReportsAValuePerActivityInRange() {
		User athlete = saveAthlete("mcp-above-z2-load@example.cc");
		saveFtpAnchor(athlete, 260, LocalDate.of(2026, 1, 1));
		Activity above = newBikeActivity(athlete, "Above", Instant.parse("2026-02-01T07:00:00Z"),
				(int) Math.round(0.80 * 260), 3600);
		Activity below = newBikeActivity(athlete, "Below", Instant.parse("2026-02-02T07:00:00Z"),
				(int) Math.round(0.50 * 260), 3600);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listActivityAboveZ2Load("ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 28), null, null);

		assertThat(result.get("field")).isEqualTo("ftp");
		@SuppressWarnings("unchecked")
		List<Map<String, Object>> data = (List<Map<String, Object>>) result.get("data");
		Map<String, Object> byAbove = data.stream().filter(r -> r.get("activity_id").equals(above.getId())).findFirst().orElseThrow();
		Map<String, Object> byBelow = data.stream().filter(r -> r.get("activity_id").equals(below.getId())).findFirst().orElseThrow();
		assertThat((Double) byAbove.get("above_z2_load")).isGreaterThan(0.0);
		assertThat((Double) byBelow.get("above_z2_load")).isEqualTo(0.0);
	}

	@Test
	void listActivityAboveZ2LoadReportsNullWithNoInEffectAnchor() {
		User athlete = saveAthlete("mcp-above-z2-load-null@example.cc");
		Activity activity = newBikeActivity(athlete, "Ride", Instant.parse("2026-02-01T07:00:00Z"), 220, 3600);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listActivityAboveZ2Load("ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 28), null, null);

		@SuppressWarnings("unchecked")
		List<Map<String, Object>> data = (List<Map<String, Object>>) result.get("data");
		assertThat(data).hasSize(1);
		assertThat(data.get(0).get("activity_id")).isEqualTo(activity.getId());
		assertThat(data.get(0).get("above_z2_load")).isNull();
	}

	@Test
	void listActivityAboveZ2LoadAppliesAnExplicitReferenceToEveryActivity() {
		User athlete = saveAthlete("mcp-above-z2-load-reference@example.cc");
		newBikeActivity(athlete, "Ride", Instant.parse("2026-02-01T07:00:00Z"), (int) Math.round(0.80 * 300), 3600);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.listActivityAboveZ2Load(
				"ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 28), 300.0, null);

		@SuppressWarnings("unchecked")
		List<Map<String, Object>> data = (List<Map<String, Object>>) result.get("data");
		// No ThresholdHistory row exists at all - without the override this would be null.
		assertThat((Double) data.get(0).get("above_z2_load")).isGreaterThan(0.0);
	}

	@Test
	void listActivityAboveZ2LoadExcludesDuplicatesByDefault() {
		User athlete = saveAthlete("mcp-above-z2-load-dup@example.cc");
		Activity primary = newBikeActivity(athlete, "Primary", Instant.parse("2026-02-01T07:00:00Z"), 220, 3600);
		Activity duplicate = newBikeActivity(athlete, "Duplicate", Instant.parse("2026-02-01T07:00:00Z"), 220, 3600);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);
		authAs(athlete.getId(), "activities:read");

		var defaultResult = athleteProfileTools.listActivityAboveZ2Load("ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 28), null, null);
		var withDupResult = athleteProfileTools.listActivityAboveZ2Load("ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 28), null, true);

		@SuppressWarnings("unchecked")
		List<Map<String, Object>> defaultData = (List<Map<String, Object>>) defaultResult.get("data");
		@SuppressWarnings("unchecked")
		List<Map<String, Object>> withDupData = (List<Map<String, Object>>) withDupResult.get("data");
		assertThat(defaultData).hasSize(1);
		assertThat(withDupData).hasSize(2);
	}

	@Test
	void listActivityAboveZ2LoadRejectsAnUnknownField() {
		User athlete = saveAthlete("mcp-above-z2-load-field@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.listActivityAboveZ2Load(
				"not_a_field", LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void listActivityAboveZ2LoadRejectsFromAfterTo() {
		User athlete = saveAthlete("mcp-above-z2-load-range@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> athleteProfileTools.listActivityAboveZ2Load(
				"ftp", LocalDate.of(2026, 2, 1), LocalDate.of(2026, 1, 1), null, null))
				.isInstanceOf(com.cadence.api.common.error.ValidationException.class);
	}

	@Test
	void getImportSettingsReturnsTheAthletesOverlapHandling() {
		User athlete = saveAthlete("mcp-import-settings@example.cc");
		athlete.setOverlapHandling(OverlapHandling.MARK);
		userRepository.save(athlete);
		authAs(athlete.getId(), "activities:read");

		var result = athleteProfileTools.getImportSettings();

		assertThat(result.get("overlap_handling")).isEqualTo(OverlapHandling.MARK);
	}

	@Test
	void updateImportSettingsChangesTheAthletesOverlapHandling() {
		User athlete = saveAthlete("mcp-import-settings-update@example.cc");
		authAs(athlete.getId(), "activities:read", "activities:write");

		var result = athleteProfileWriteTools.updateImportSettings("flag");

		assertThat(result.get("overlap_handling")).isEqualTo(OverlapHandling.FLAG);
		User reloaded = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(reloaded.getOverlapHandling()).isEqualTo(OverlapHandling.FLAG);
	}

	@Test
	void updateImportSettingsRejectsAnUnknownValue() {
		User athlete = saveAthlete("mcp-import-settings-bad@example.cc");
		authAs(athlete.getId(), "activities:read", "activities:write");

		assertThatThrownBy(() -> athleteProfileWriteTools.updateImportSettings("not-a-real-mode"))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void getActivityCustomSplitsParsesAMileStepAndRejectsOtherAthletesActivity() {
		User athlete = saveAthlete("mcp-act-custom-splits@example.cc");
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Easy run");
		activity.setStartDate(Instant.parse("2026-10-12T08:00:00Z"));
		activity.setDistanceKm(5.0);
		activity.setMovingTime(1500);
		activityRepository.save(activity);
		for (int t = 0; t <= 1500; t += 10) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), activity.getStartDate().plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setDistanceKm(Math.round(t / 300.0 * 10000) / 10000.0);
			recordRepository.save(record);
		}
		authAs(athlete.getId(), "activities:read");

		ActivitySplitsResponse result = activityReadTools.getActivityCustomSplits(
				activity.getId(), List.of(new McpCustomSplitStepInput("distance", null, "1mi", "Mile 1")));

		assertThat(result.splits().get(0).label()).isEqualTo("Mile 1");
		assertThat(result.splits().get(0).endKm()).isCloseTo(1.609, org.assertj.core.api.Assertions.within(0.01));

		User outsider = saveAthlete("mcp-act-custom-splits-outsider@example.cc");
		authAs(outsider.getId(), "activities:read");
		assertThatThrownBy(() -> activityReadTools.getActivityCustomSplits(
				activity.getId(), List.of(new McpCustomSplitStepInput("time", 60, null, null))))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void getRaceCustomSplitsUsesTheRacesOwnGoalPace() {
		User athlete = saveAthlete("mcp-race-custom-splits@example.cc");
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("5k time trial");
		activity.setStartDate(Instant.parse("2026-10-12T08:00:00Z"));
		activity.setDistanceKm(5.0);
		activity.setMovingTime(1500);
		activityRepository.save(activity);
		for (int t = 0; t <= 1500; t += 10) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), activity.getStartDate().plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setDistanceKm(Math.round(t / 300.0 * 10000) / 10000.0);
			recordRepository.save(record);
		}
		Race race = new Race();
		race.setAthlete(athlete);
		race.setName("5k");
		race.setDate(LocalDate.of(2026, 10, 12));
		race.setActivity(activity);
		race.setDistanceKm(5.0);
		race.setGoalTime(25 * 60); // exactly 300s/km goal pace
		raceRepository.save(race);
		authAs(athlete.getId(), "activities:read");

		Object result = raceTools.getRaceCustomSplits(
				race.getId(), List.of(new McpCustomSplitStepInput("distance", null, "1km", null)));

		assertThat(result).isInstanceOf(SplitsResponse.class);
		SplitsResponse response = (SplitsResponse) result;
		assertThat(response.ref()).isEqualTo("goal");
		assertThat(response.splits().get(0).deltaVsRefSPerKm())
				.isCloseTo(0.0, org.assertj.core.api.Assertions.within(0.5));
	}

	@Test
	void createRacePersistsWithNoBlockPlan() {
		User athlete = saveAthlete("mcp-create-race@example.cc");
		authAs(athlete.getId(), "calendar:write");

		RaceResponse response = raceTools.createRace("Goal Marathon", "2026-10-12", "run", null, 42.195, null, null,
				null, null, null, null, null, null, null, null, null);

		assertThat(response.name()).isEqualTo("Goal Marathon");
		assertThat(response.priority()).isEqualTo("A");
		assertThat(response.blockWeeks()).isEqualTo(16);
		assertThat(response.blockWeeksRequested()).isNull();
	}

	@Test
	void createRaceExplicitBlockPlanRoundTrips() {
		User athlete = saveAthlete("mcp-create-race-explicit@example.cc");
		authAs(athlete.getId(), "calendar:write");

		RaceResponse response = raceTools.createRace("Goal Marathon", "2026-10-12", "run", null, null, null, null,
				null, null, null, null, 20, 8, 7, 2, 3);

		assertThat(response.blockWeeksRequested()).isEqualTo(20);
		assertThat(response.blockWeeks()).isEqualTo(20);
		Race persisted = raceRepository.findById(response.id()).orElseThrow();
		assertThat(persisted.getBaseWeeksRequested()).isEqualTo(8);
	}

	@Test
	void createRacePhaseWeeksNotSummingToBlockWeeksAreRejected() {
		User athlete = saveAthlete("mcp-create-race-sum@example.cc");
		authAs(athlete.getId(), "calendar:write");

		assertThatThrownBy(() -> raceTools.createRace("Goal Marathon", "2026-10-12", "run", null, null, null, null,
				null, null, null, null, 20, 5, 5, 2, 3))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void createRaceBlockPlanFieldsAreRejectedOnABcRace() {
		User athlete = saveAthlete("mcp-create-race-bc@example.cc");
		authAs(athlete.getId(), "calendar:write");

		assertThatThrownBy(() -> raceTools.createRace("Tune-up Half", "2026-09-14", "run", "B", null, null, null,
				null, null, null, null, 10, null, null, null, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void createRaceRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-create-race-scope@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> raceTools.createRace("Goal Marathon", "2026-10-12", "run", null, null, null, null,
				null, null, null, null, null, null, null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void createBikePersistsWithDefaults() {
		User athlete = saveAthlete("mcp-gear-create-bike@example.cc");
		authAs(athlete.getId(), "gear:write");

		BikeResponse response = gearWriteTools.createBike("Tarmac SL7", "road", "Dura-Ace", 1200);

		assertThat(response.name()).isEqualTo("Tarmac SL7");
		assertThat(response.distanceKm()).isEqualTo(1200);
		Bike persisted = bikeRepository.findById(response.id()).orElseThrow();
		assertThat(persisted.getAthlete().getId()).isEqualTo(athlete.getId());
	}

	@Test
	void createBikeRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-gear-create-bike-scope@example.cc");
		authAs(athlete.getId(), "activities:read");

		assertThatThrownBy(() -> gearWriteTools.createBike("Tarmac SL7", null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void updateBikeChangesOnlyPassedFields() {
		User athlete = saveAthlete("mcp-gear-update-bike@example.cc");
		authAs(athlete.getId(), "gear:write");
		BikeResponse created = gearWriteTools.createBike("Original", "road", null, null);

		BikeResponse updated = gearWriteTools.updateBike(created.id(), "Renamed", null, null, 500);

		assertThat(updated.name()).isEqualTo("Renamed");
		assertThat(updated.kind().wireValue()).isEqualTo("road");
		assertThat(updated.distanceKm()).isEqualTo(500);
	}

	@Test
	void updateBikeFromAnotherAthleteIsRejected() {
		User owner = saveAthlete("mcp-gear-update-bike-owner@example.cc");
		User other = saveAthlete("mcp-gear-update-bike-other@example.cc");
		authAs(owner.getId(), "gear:write");
		BikeResponse created = gearWriteTools.createBike("Tarmac SL7", null, null, null);

		authAs(other.getId(), "gear:write");
		assertThatThrownBy(() -> gearWriteTools.updateBike(created.id(), "Hijacked", null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void deleteBikeRemovesIt() {
		User athlete = saveAthlete("mcp-gear-delete-bike@example.cc");
		authAs(athlete.getId(), "gear:write");
		BikeResponse created = gearWriteTools.createBike("Doomed", null, null, null);

		gearWriteTools.deleteBike(created.id());

		assertThat(bikeRepository.findById(created.id())).isEmpty();
	}

	@Test
	void deleteBikeFromAnotherAthleteIsRejected() {
		User owner = saveAthlete("mcp-gear-delete-bike-owner@example.cc");
		User other = saveAthlete("mcp-gear-delete-bike-other@example.cc");
		authAs(owner.getId(), "gear:write");
		BikeResponse created = gearWriteTools.createBike("Tarmac SL7", null, null, null);

		authAs(other.getId(), "gear:write");
		assertThatThrownBy(() -> gearWriteTools.deleteBike(created.id())).isInstanceOf(ForbiddenException.class);
		assertThat(bikeRepository.findById(created.id())).isPresent();
	}

	@Test
	void searchShoeCatalogFiltersByManufacturerOrModel() {
		// Fake, distinctive manufacturer names - the real shoe catalog is seeded with real
		// brands by a Flyway migration, so a count-based assertion must avoid colliding with
		// that pre-existing seeded data.
		User athlete = saveAthlete("mcp-gear-search-catalog@example.cc");
		authAs(athlete.getId(), "activities:read");
		saveShoeModelVersion("Zzyzx", "Vaporfly", "3");
		saveShoeModelVersion("Qorvex", "Nimbus", "25");

		List<ShoeCatalogEntryResponse> results = gearReadTools.searchShoeCatalog("zzyzx");

		assertThat(results).hasSize(1);
		assertThat(results.get(0).manufacturer()).isEqualTo("Zzyzx");
	}

	@Test
	void createShoePersistsAndDefaultsName() {
		User athlete = saveAthlete("mcp-gear-create-shoe@example.cc");
		authAs(athlete.getId(), "gear:write");
		ShoeModelVersion smv = saveShoeModelVersion("Nike", "Vaporfly", "3");

		ShoeResponse response = gearWriteTools.createShoe(smv.getId(), "Volt / Black", null, null, null);

		assertThat(response.name()).isEqualTo("Nike Vaporfly 3 Volt / Black");
		Shoe persisted = shoeRepository.findById(response.id()).orElseThrow();
		assertThat(persisted.getAthlete().getId()).isEqualTo(athlete.getId());
	}

	@Test
	void createShoeRejectsWithoutTheWriteScope() {
		User athlete = saveAthlete("mcp-gear-create-shoe-scope@example.cc");
		authAs(athlete.getId(), "activities:read");
		ShoeModelVersion smv = saveShoeModelVersion("Nike", "Vaporfly", "3");

		assertThatThrownBy(() -> gearWriteTools.createShoe(smv.getId(), "Volt", null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void updateShoeRetiresIt() {
		User athlete = saveAthlete("mcp-gear-update-shoe@example.cc");
		authAs(athlete.getId(), "gear:write");
		ShoeModelVersion smv = saveShoeModelVersion("Nike", "Vaporfly", "3");
		ShoeResponse created = gearWriteTools.createShoe(smv.getId(), "Volt", "Race Flyers", null, null);

		gearWriteTools.updateShoe(created.id(), null, null, null, null, true);

		Shoe persisted = shoeRepository.findById(created.id()).orElseThrow();
		assertThat(persisted.isRetired()).isTrue();
	}

	@Test
	void updateShoeFromAnotherAthleteIsRejected() {
		User owner = saveAthlete("mcp-gear-update-shoe-owner@example.cc");
		User other = saveAthlete("mcp-gear-update-shoe-other@example.cc");
		authAs(owner.getId(), "gear:write");
		ShoeModelVersion smv = saveShoeModelVersion("Nike", "Vaporfly", "3");
		ShoeResponse created = gearWriteTools.createShoe(smv.getId(), "Volt", null, null, null);

		authAs(other.getId(), "gear:write");
		assertThatThrownBy(() -> gearWriteTools.updateShoe(created.id(), "Hijacked", null, null, null, null))
				.isInstanceOf(ForbiddenException.class);
	}

	@Test
	void deleteShoeRemovesIt() {
		User athlete = saveAthlete("mcp-gear-delete-shoe@example.cc");
		authAs(athlete.getId(), "gear:write");
		ShoeModelVersion smv = saveShoeModelVersion("Nike", "Vaporfly", "3");
		ShoeResponse created = gearWriteTools.createShoe(smv.getId(), "Volt", null, null, null);

		gearWriteTools.deleteShoe(created.id());

		assertThat(shoeRepository.findById(created.id())).isEmpty();
	}

	@Test
	void createShoeCatalogEntryPersists() {
		User athlete = saveAthlete("mcp-gear-create-catalog@example.cc");
		authAs(athlete.getId(), "gear:write");

		ShoeCatalogEntryResponse response = gearWriteTools.createShoeCatalogEntry("Hoka", "Rocket X", "2");

		assertThat(response.manufacturer()).isEqualTo("Hoka");
		assertThat(response.version()).isEqualTo("2");
		assertThat(shoeModelRepository.findFirstByManufacturerIgnoreCaseAndModelIgnoreCase("Hoka", "Rocket X"))
				.isPresent();
	}
}
