package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamRepairProposalService.RepairProposal;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.mcp.tools.activities.ActivityReadTools;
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
 * Issue #636 (part 2): ActivityStreamRepairProposalService, POST .../streams/repair-proposal and
 * the propose_stream_repair MCP tool. The pure maths is in StreamRepairTest; these cover loading,
 * flagged detection, the guardrails shared with patch, and that nothing is written. Mirrors
 * backend's activities/tests/test_stream_repair_proposal.py.
 */
@AutoConfigureMockMvc
class StreamRepairProposalIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private ActivityStreamRepairProposalService proposalService;
	@Autowired
	private ActivityStreamPatchService patchService;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityReadTools activityReadTools;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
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
				.create(user, new CreateAccessTokenRequest("repair-test", List.of("activities:read"), null, null),
						Set.of())
				.secret();
	}

	private int heartrateAt(Activity activity, int t) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).get(t).getHeartrate();
	}

	@Test
	void explicitSegmentsAreProposedAndNothingIsWritten() {
		User athlete = newAthlete("java-repair-explicit@example.cc");
		Activity activity = newActivity(athlete, 300,
				(record, t) -> record.setHeartrate(t >= 100 && t < 110 ? 170 : 130));

		RepairProposal result = proposalService.propose(activity.getId(), "heartrate", List.of(List.of(100, 109)),
				null, null, null, null);

		assertThat(result.segments()).hasSize(1);
		assertThat(result.segments().get(0).methodUsed()).isEqualTo("interpolate");
		assertThat(result.segments().get(0).proposed()).containsOnly(130);
		assertThat(result.segments().get(0).original()).containsOnly(170);
		assertThat(result.segments().get(0).stats().meanDelta()).isEqualTo(-40.0);
		assertThat(result.segments().get(0).stats().maxAbsDelta()).isEqualTo(40);
		assertThat(heartrateAt(activity, 105)).isEqualTo(170);
		assertThat(streamPatchRepository.findByActivityIdAndField(activity.getId(), "heartrate")).isEmpty();
	}

	@Test
	void flaggedSegmentsAreDetectedNowWithTheGivenKind() {
		User athlete = newAthlete("java-repair-flagged@example.cc");
		Activity activity = newActivity(athlete, 300,
				(record, t) -> record.setHeartrate(t == 150 ? 178 : 155 + t % 3 - 1));

		RepairProposal result = proposalService.propose(activity.getId(), "heartrate", "flagged", Kind.SPIKE, null,
				null, null);

		assertThat(result.segments()).hasSize(1);
		assertThat(result.segments().get(0).startT()).isEqualTo(150);
		assertThat(result.segments().get(0).endT()).isEqualTo(150);
		assertThat(result.segments().get(0).proposed().get(0)).isBetween(150, 160);
	}

	@Test
	void flaggedNeedsAKind() {
		User athlete = newAthlete("java-repair-needs-kind@example.cc");
		Activity activity = newActivity(athlete, 60, (record, t) -> record.setHeartrate(130));

		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "heartrate", "flagged", null, null, null,
				null)).isInstanceOf(ValidationException.class);
	}

	@Test
	void aStretchOverlappingAnActivePatchIsAConflict() {
		User athlete = newAthlete("java-repair-overlap@example.cc");
		Activity activity = newActivity(athlete, 120, (record, t) -> record.setHeartrate(130));
		Activity source = newActivity(athlete, 120, (record, t) -> record.setHeartrate(140));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(activity.getId(), source.getId(),
				"heartrate", 0, false, "strap");
		patchService.patchStream(activity.getId(), "heartrate", attach.sourceId(), List.of(new Segment(50, 60)), null,
				null, false);

		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "heartrate", List.of(List.of(55, 70)),
				null, null, null, null)).isInstanceOf(ConflictException.class);
	}

	@Test
	void theTotalIsCappedAndOverlappingRequestedSegmentsAreRejected() {
		User athlete = newAthlete("java-repair-cap@example.cc");
		Activity activity = newActivity(athlete, 120, (record, t) -> record.setHeartrate(130));

		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "heartrate", List.of(List.of(0, 3600)),
				null, null, null, null)).isInstanceOf(ValidationException.class);
		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "heartrate",
				List.of(List.of(10, 30), List.of(20, 40)), null, null, null, null))
						.isInstanceOf(ValidationException.class);
	}

	@Test
	void heartRateIsClampedToTheAthletesThresholds() {
		User athlete = newAthlete("java-repair-clamp@example.cc");
		athlete.setMaxHr(150);
		athlete.setRestingHr(50);
		userRepository.save(athlete);
		Activity activity = newActivity(athlete, 200,
				(record, t) -> record.setHeartrate(t >= 50 && t < 150 ? 200 : 120));

		RepairProposal result = proposalService.propose(activity.getId(), "heartrate", List.of(List.of(50, 149)),
				null, null, null, null);

		assertThat(result.segments().get(0).proposed()).allMatch(v -> v >= 50 && v <= 150);
	}

	@Test
	void powerIsInterpolatedOnlyAndOtherFieldsAreRejected() {
		User athlete = newAthlete("java-repair-power@example.cc");
		Activity activity = newActivity(athlete, 120, (record, t) -> {
			record.setPower(t >= 60 && t < 64 ? 1200 : 220);
			record.setCadence(80);
		});

		RepairProposal result = proposalService.propose(activity.getId(), "power", List.of(List.of(60, 63)), null,
				null, null, null);

		assertThat(result.segments().get(0).proposed()).containsOnly(220);
		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "power", List.of(List.of(60, 63)), null,
				null, "model", null)).isInstanceOf(ValidationException.class);
		assertThatThrownBy(() -> proposalService.propose(activity.getId(), "cadence", List.of(List.of(60, 63)), null,
				null, null, null)).isInstanceOf(ValidationException.class);
	}

	@Test
	void aLongFlaggedBlockIsFilledFromThePowerModel() {
		User athlete = newAthlete("java-repair-model@example.cc");
		double alpha = 1 - Math.exp(-1.0 / 45);
		double[] smoothed = { 0.0 };
		Activity activity = newActivity(athlete, 2400, (record, t) -> {
			int power = (t / 300) % 2 == 0 ? 160 : 260;
			smoothed[0] += alpha * (power - smoothed[0]);
			record.setPower(power);
			record.setHeartrate((int) Math.rint(60 + 0.4 * smoothed[0]) + (t >= 1200 && t < 1320 ? 40 : 0));
		});

		RepairProposal result = proposalService.propose(activity.getId(), "heartrate", "flagged", Kind.HR_MODEL,
				null, null, null);

		assertThat(result.model()).isNotNull();
		assertThat(result.model().fitSource()).isEqualTo("activity");
		assertThat(result.segments()).hasSize(1);
		var segment = result.segments().get(0);
		assertThat(segment.startT()).isEqualTo(1200);
		assertThat(segment.endT()).isEqualTo(1319);
		assertThat(segment.methodUsed()).isEqualTo("model");
		for (int i = 0; i < segment.proposed().size(); i++) {
			assertThat(Math.abs(segment.proposed().get(i) - (segment.original().get(i) - 40))).isLessThanOrEqualTo(4);
		}
	}

	@Test
	void restEndpointReturnsTheProposalAndWritesNothing() throws Exception {
		User athlete = newAthlete("java-repair-rest@example.cc");
		Activity activity = newActivity(athlete, 200,
				(record, t) -> record.setHeartrate(t >= 80 && t < 90 ? 180 : 130));

		mockMvc.perform(post("/v1/activities/" + activity.getId() + "/streams/repair-proposal")
				.header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content("{\"field\":\"heartrate\",\"segments\":[[80,89]],\"method\":\"interpolate\"}"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.method").value("interpolate"))
				.andExpect(jsonPath("$.model").isEmpty())
				.andExpect(jsonPath("$.segments[0].anchors.left").value(130.0))
				.andExpect(jsonPath("$.segments[0].anchors.right").value(130.0))
				.andExpect(jsonPath("$.segments[0].t[0]").value(80))
				.andExpect(jsonPath("$.segments[0].proposed[0]").value(130))
				.andExpect(jsonPath("$.segments[0].stats.mean_delta").value(-50.0))
				.andExpect(jsonPath("$.segments[0].stats.max_abs_delta").value(50))
				.andExpect(jsonPath("$.segments[0].method_used").value("interpolate"));
		assertThat(streamPatchRepository.findByActivityIdAndField(activity.getId(), "heartrate")).isEmpty();
		assertThat(heartrateAt(activity, 85)).isEqualTo(180);
	}

	@Test
	void restEndpointRejectsBadInputAndOtherAthletes() throws Exception {
		User athlete = newAthlete("java-repair-rest-bad@example.cc");
		User stranger = newAthlete("java-repair-rest-stranger@example.cc");
		Activity activity = newActivity(athlete, 60, (record, t) -> record.setHeartrate(130));
		String url = "/v1/activities/" + activity.getId() + "/streams/repair-proposal";

		mockMvc.perform(post(url).header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content("{\"field\":\"heartrate\",\"segments\":\"nope\"}"))
				.andExpect(status().isBadRequest());
		mockMvc.perform(post(url).header("Authorization", bearer(stranger)).contentType(MediaType.APPLICATION_JSON)
				.content("{\"field\":\"heartrate\",\"segments\":[[1,2]]}"))
				.andExpect(status().isForbidden());
	}

	@Test
	void theMcpToolThinsALongSegmentButKeepsFullResolutionStats() {
		User athlete = newAthlete("java-repair-mcp@example.cc");
		Activity activity = newActivity(athlete, 400,
				(record, t) -> record.setHeartrate(t >= 100 && t < 300 ? 180 : 130));
		AuthContextHolder.set(AuthContext.self(athlete.getId(), Set.of("activities:read"),
				AuthContext.CredentialKind.PERSONAL_ACCESS_TOKEN));

		RepairProposal result = activityReadTools.proposeStreamRepair(activity.getId(), "heartrate",
				List.of(List.of(100, 299)), null, "interpolate", null, null, null, null, null, null, null, null, null, null, null, null);

		var segment = result.segments().get(0);
		assertThat(segment.t()).hasSize(14).startsWith(100, 115);
		assertThat(segment.proposed()).hasSize(14);
		assertThat(segment.stats().meanDelta()).isEqualTo(-50.0);
	}
}
