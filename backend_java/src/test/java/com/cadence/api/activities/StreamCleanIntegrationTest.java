package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamCleanService.StreamCleanResult;
import com.cadence.api.activities.dto.StreamCleanRequest;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.common.error.ForbiddenException;
import com.cadence.api.mcp.tools.activities.ActivityReadTools;
import com.cadence.api.mcp.tools.activities.ActivityWriteTools;
import com.cadence.api.security.AuthContext;
import com.cadence.api.security.AuthContextHolder;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.BiConsumer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Issue #636 (part 3): ActivityStreamCleanService, POST .../streams/clean, GET .../streams/patches
 * and the clean_stream / list_stream_patches MCP tools, plus unpatch for the new patch modes.
 * Mirrors backend's activities/tests/test_stream_clean.py.
 */
@AutoConfigureMockMvc
class StreamCleanIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private ActivityStreamCleanService cleanService;
	@Autowired
	private ActivityStreamPatchService patchService;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityReadTools activityReadTools;
	@Autowired
	private ActivityWriteTools activityWriteTools;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
	@Autowired
	private ActivitySourceRepository activitySourceRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;

	@AfterEach
	void clearAuthContext() {
		AuthContextHolder.clear();
	}

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, int count, BiConsumer<Record, Integer> customize) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Run");
		activity.setStartDate(START);
		activity = activityRepository.save(activity);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < count; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			customize.accept(record, t);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return activity;
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("clean-test", List.of("activities:read", "activities:write"), null, null),
						Set.of())
				.secret();
	}

	private int heartrateAt(Activity activity, int t) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).get(t).getHeartrate();
	}

	private Activity spiked(String email) {
		User athlete = newAthlete(email);
		return newActivity(athlete, 300, (record, t) -> record.setHeartrate(t >= 100 && t < 110 ? 200 : 130));
	}

	private List<Integer> heartrates(Activity activity) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).stream().map(Record::getHeartrate).toList();
	}

	private StreamCleanResult clean(Activity activity, Object segments, boolean preview) {
		try {
			return cleanService.cleanStream(activity.getId(), "heartrate", segments, null, null, null, null, null,
					preview, false);
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			return signal.result();
		}
	}

	@Test
	void cleanWritesTheFillRecomputesStatsAndUndoRestoresEverything() {
		Activity activity = spiked("java-clean-roundtrip@example.cc");
		List<Integer> before = heartrates(activity);

		StreamCleanResult result = clean(activity, List.of(List.of(100, 109)), false);

		assertThat(result.patchId()).isNotNull();
		assertThat(result.mode()).isEqualTo("interpolate");
		assertThat(heartrates(activity).subList(100, 110)).containsOnly(130);
		// The stored stats follow the records - the recompute assumption from the issue.
		assertThat(activityRepository.findById(activity.getId()).orElseThrow().getMaxHr()).isEqualTo(130);
		StreamPatch patch = streamPatchRepository.findById(result.patchId()).orElseThrow();
		assertThat(patch.getFromSource()).isNull();
		assertThat(patch.getMode()).isEqualTo("interpolate");
		assertThat(patch.getParams()).containsKey("segments");

		patchService.unpatchStream(activity.getId(), result.patchId());

		assertThat(heartrates(activity)).isEqualTo(before);
		assertThat(activityRepository.findById(activity.getId()).orElseThrow().getMaxHr()).isEqualTo(200);
	}

	@Test
	void previewReturnsTheSegmentsAndLeavesTheDatabaseUntouched() {
		Activity activity = spiked("java-clean-preview@example.cc");
		List<Integer> before = heartrates(activity);
		Integer originalMax = activityRepository.findById(activity.getId()).orElseThrow().getMaxHr();

		StreamCleanResult result = clean(activity, List.of(List.of(100, 109)), true);

		assertThat(result.patchId()).isNull();
		assertThat(result.segments()).hasSize(1);
		assertThat(result.segments().get(0).stats().maxAbsDelta()).isEqualTo(70);
		assertThat(heartrates(activity)).isEqualTo(before);
		assertThat(activityRepository.findById(activity.getId()).orElseThrow().getMaxHr()).isEqualTo(originalMax);
		assertThat(streamPatchRepository.findByActivityIdAndField(activity.getId(), "heartrate")).isEmpty();
	}

	@Test
	void flaggedSegmentsAreDetectedAndRecordedWithTheirKind() {
		User athlete = newAthlete("java-clean-flagged@example.cc");
		Activity activity = newActivity(athlete, 300,
				(record, t) -> record.setHeartrate(t == 150 ? 178 : 155 + t % 3 - 1));

		StreamCleanResult result;
		try {
			result = cleanService.cleanStream(activity.getId(), "heartrate", "flagged", Kind.SPIKE, null, null, null,
					null, false, false);
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			throw new AssertionError(signal);
		}

		assertThat(result.detectedKind()).isEqualTo("spike");
		assertThat(streamPatchRepository.findById(result.patchId()).orElseThrow().getDetectedKind())
				.isEqualTo("spike");
		assertThat(heartrateAt(activity, 150)).isNotEqualTo(178);
	}

	@Test
	void nothingToRepairCreatesNoPatch() {
		User athlete = newAthlete("java-clean-empty@example.cc");
		Activity activity = newActivity(athlete, 120, (record, t) -> record.setHeartrate(130));

		StreamCleanResult result = clean(activity, List.of(), false);

		assertThat(result.patchId()).isNull();
		assertThat(result.segments()).isEmpty();
		assertThat(streamPatchRepository.findByActivityIdAndField(activity.getId(), "heartrate")).isEmpty();
	}

	@Test
	void overlapWithAFromSourcePatchIsAConflictAndNothingIsWritten() {
		User athlete = newAthlete("java-clean-overlap@example.cc");
		Activity activity = newActivity(athlete, 120, (record, t) -> record.setHeartrate(130));
		Activity source = newActivity(athlete, 120, (record, t) -> record.setHeartrate(140));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(activity.getId(), source.getId(),
				"heartrate", 0, false, "strap");
		patchService.patchStream(activity.getId(), "heartrate", attach.sourceId(), List.of(new Segment(50, 60)), null,
				null, false);
		List<Integer> before = heartrates(activity);

		assertThatThrownBy(() -> clean(activity, List.of(List.of(55, 70)), false))
				.isInstanceOf(ConflictException.class);

		assertThat(heartrates(activity)).isEqualTo(before);
	}

	@Test
	void aSecondCleanOverAnActiveCleanIsAConflict() {
		Activity activity = spiked("java-clean-twice@example.cc");
		clean(activity, List.of(List.of(100, 109)), false);

		assertThatThrownBy(() -> clean(activity, List.of(List.of(105, 115)), false))
				.isInstanceOf(ConflictException.class);
	}

	@Test
	void mismatchedProposalStatsAreAConflictAndMatchingOnesApply() {
		Activity activity = spiked("java-clean-stats@example.cc");
		List<Integer> before = heartrates(activity);
		List<StreamCleanRequest.ProposalStat> wrong = List.of(new StreamCleanRequest.ProposalStat(1.0, 2));

		assertThatThrownBy(() -> cleanService.cleanStream(activity.getId(), "heartrate", List.of(List.of(100, 109)),
				null, null, null, null, wrong, false, false)).isInstanceOf(ConflictException.class);
		assertThat(heartrates(activity)).isEqualTo(before);

		List<StreamCleanRequest.ProposalStat> right = List.of(new StreamCleanRequest.ProposalStat(-70.0, 70));
		StreamCleanResult result = cleanService.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, null, right, false, false);
		assertThat(result.patchId()).isNotNull();
	}

	@Test
	void theTotalIsCappedLikePatch() {
		User athlete = newAthlete("java-clean-cap@example.cc");
		Activity activity = newActivity(athlete, 60, (record, t) -> record.setHeartrate(130));

		assertThatThrownBy(() -> clean(activity, List.of(List.of(0, 3600)), false))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void theDatabasePairsASourceWithFromSourceModeOnly() {
		Activity activity = spiked("java-clean-check@example.cc");
		Activity other = newActivity(activity.getAthlete(), 120, (record, t) -> record.setHeartrate(140));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(activity.getId(), other.getId(),
				"heartrate", 0, false, "strap");

		StreamPatch noSource = basePatch(activity);
		noSource.setMode("from_source");
		StreamPatch strayInterpolate = basePatch(activity);
		strayInterpolate.setMode("interpolate");
		strayInterpolate.setFromSource(activitySourceRepository.findById(attach.sourceId()).orElseThrow());

		assertThatThrownBy(() -> streamPatchRepository.saveAndFlush(noSource)).isInstanceOf(Exception.class);
		assertThatThrownBy(() -> streamPatchRepository.saveAndFlush(strayInterpolate)).isInstanceOf(Exception.class);
	}

	private StreamPatch basePatch(Activity activity) {
		StreamPatch patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setSegments(List.of());
		patch.setPreviousValues(Map.of());
		return patch;
	}

	@Test
	void listShowsAppliedAndUndonePatchesAcrossModes() {
		Activity activity = spiked("java-clean-list@example.cc");
		StreamCleanResult result = clean(activity, List.of(List.of(100, 109)), false);

		var applied = cleanService.listPatches(activity.getId(), null);
		assertThat(applied).hasSize(1);
		assertThat(applied.get(0).id()).isEqualTo(result.patchId());
		assertThat(applied.get(0).mode()).isEqualTo("interpolate");
		assertThat(applied.get(0).segments()).containsExactly(List.of(100, 109));
		assertThat(applied.get(0).undoneAt()).isNull();

		patchService.unpatchStream(activity.getId(), result.patchId());
		assertThat(cleanService.listPatches(activity.getId(), "heartrate").get(0).undoneAt()).isNotNull();
		assertThat(cleanService.listPatches(activity.getId(), "power")).isEmpty();
	}

	@Test
	void restCleanListAndUnpatchRoundTripWithPermissions() throws Exception {
		Activity activity = spiked("java-clean-rest@example.cc");
		User athlete = activity.getAthlete();
		User stranger = newAthlete("java-clean-rest-stranger@example.cc");
		String clean = "/v1/activities/" + activity.getId() + "/streams/clean";
		String body = "{\"field\":\"heartrate\",\"segments\":[[100,109]]";

		mockMvc.perform(post(clean).header("Authorization", bearer(stranger)).contentType(MediaType.APPLICATION_JSON)
				.content(body + "}")).andExpect(status().isForbidden());
		mockMvc.perform(post(clean).header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content(body + ",\"preview\":true}"))
				.andExpect(status().isOk()).andExpect(jsonPath("$.patch_id").isEmpty());
		mockMvc.perform(post(clean).header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content(body + "}"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.mode").value("interpolate"))
				.andExpect(jsonPath("$.segments[0].method_used").value("interpolate"))
				.andExpect(jsonPath("$.segments[0].stats.mean_delta").value(-70.0))
				.andExpect(jsonPath("$.segments[0].stats.max_abs_delta").value(70));
		mockMvc.perform(get("/v1/activities/" + activity.getId() + "/streams/patches")
				.header("Authorization", bearer(athlete)))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.data[0].mode").value("interpolate"))
				.andExpect(jsonPath("$.data[0].undone_at").isEmpty());
		mockMvc.perform(post("/v1/activities/" + activity.getId() + "/streams/unpatch")
				.header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON).content("{}"))
				.andExpect(status().isOk());
		assertThat(heartrates(activity).subList(100, 110)).containsOnly(200);
		mockMvc.perform(post(clean).header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content(body + ",\"method\":\"bogus\"}")).andExpect(status().isBadRequest());
	}

	@Test
	void theMcpToolsPreviewByDefaultListAndNeedTheWriteScope() {
		Activity activity = spiked("java-clean-mcp@example.cc");
		User athlete = activity.getAthlete();
		AuthContextHolder.set(AuthContext.self(athlete.getId(), Set.of("activities:read", "activities:write"),
				AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));

		var previewedWithRebuild = activityWriteTools.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, null, null, null, null, null, null, null, null, null,
				null, null, null, null);
		StreamCleanResult previewed = previewedWithRebuild.result();
		assertThat(previewed.patchId()).isNull();
		// Issue #652: a preview changes nothing, so it queues no rebuild.
		assertThat(previewedWithRebuild.thresholdRebuild()).isNull();
		assertThat(heartrates(activity).subList(100, 110)).containsOnly(200);

		var appliedWithRebuild = activityWriteTools.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, false, null, null, null, null, null, null, null, null, null,
				null, null, null);
		StreamCleanResult applied = appliedWithRebuild.result();
		assertThat(applied.patchId()).isNotNull();
		// Issue #732: decay is off, so heart rate can't change any threshold ledger.
		assertThat(appliedWithRebuild.thresholdRebuild()).isEqualTo("not_needed");
		assertThat(appliedWithRebuild.thresholdRebuildJobId()).isNull();
		assertThat(activityReadTools.listStreamPatches(activity.getId(), null).get("data")).asList().hasSize(1);

		assertThatThrownBy(() -> activityWriteTools.cleanStream(activity.getId(), "heartrate", "garbage", null, null,
				null, null, null, null, null, null, null, null, null, null, null, null, null, null))
						.isInstanceOf(ValidationException.class);

		AuthContextHolder.set(AuthContext.self(athlete.getId(), Set.of("activities:read"),
				AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));
		assertThatThrownBy(() -> activityWriteTools.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, null, null, null, null, null, null, null, null, null,
				null, null, null, null)).isInstanceOf(ForbiddenException.class);
	}
}
