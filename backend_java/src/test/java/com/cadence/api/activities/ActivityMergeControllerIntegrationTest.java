package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.athletes.HrSource;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.List;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Pins the actual HTTP binding of POST .../merge's JSON body on {@code ActivityController} -
 * {@code ActivityMergeServiceIntegrationTest} calls {@code ActivityMergeService} directly,
 * bypassing the controller and its {@code @Valid}/{@code NullPolicyConverter} layer entirely.
 * See {@code OnOverlapRequestParamIntegrationTest}'s own Javadoc for why that gap matters: a
 * service-level test alone wouldn't have caught #498's on_overlap param-binding bug either.
 */
@AutoConfigureMockMvc
class ActivityMergeControllerIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;
	@Autowired
	private com.cadence.api.athletes.ThresholdRebuildJobRepository jobRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test User");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, String name) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName(name);
		activity.setStartDate(START);
		return activityRepository.save(activity);
	}

	private void addHeartrateRecords(Activity activity, int count, int heartrate) {
		for (int t = 0; t < count; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setHeartrate(heartrate);
			recordRepository.save(record);
		}
	}

	private void addPowerAndCadenceRecords(Activity activity, int count, java.util.function.IntUnaryOperator power,
			int cadence) {
		for (int t = 0; t < count; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(power.applyAsInt(t));
			record.setCadence(cadence);
			recordRepository.save(record);
		}
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("merge-test", List.of("activities:write"), null, null), Set.of())
				.secret();
	}

	@Test
	void mergeAsJsonBindsNullPolicyAndReturnsAResult() throws Exception {
		User athlete = newAthlete("merge-controller@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		// hide_source/preview deliberately omitted - confirms they default to false rather than
		// 400ing (see MergeActivitiesRequest's own Javadoc for why they're boxed, not primitive).
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"name\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.merge_id").exists())
				.andExpect(jsonPath("$.offset_seconds").value(0))
				.andExpect(jsonPath("$.source_hidden").value(false));
	}

	@Test
	void mergeBindsZeroPolicyAndMasksAConfirmedDropoutByDefault() throws Exception {
		User athlete = newAthlete("merge-controller-zero-policy@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		addPowerAndCadenceRecords(target, 10, t -> 200 + t, 85);
		addPowerAndCadenceRecords(source, 10, t -> t == 4 || t == 5 ? 0 : 300 + t, 85);
		// zero_policy omitted entirely - confirms the documented default (as_null) applies.
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"power\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.field_counts.power.dropouts_nulled").value(2))
				.andExpect(jsonPath("$.field_counts.power.copied").value(8));
	}

	@Test
	void mergeBindsZeroPolicyKeepAndCopiesTheDropoutThrough() throws Exception {
		User athlete = newAthlete("merge-controller-zero-policy-keep@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		addPowerAndCadenceRecords(target, 10, t -> 200 + t, 85);
		addPowerAndCadenceRecords(source, 10, t -> t == 4 || t == 5 ? 0 : 300 + t, 85);
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"power\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"zero_policy\":\"keep\"}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.field_counts.power.dropouts_nulled").value(0))
				.andExpect(jsonPath("$.field_counts.power.copied").value(10));
	}

	@Test
	void mergeRejectsAnEmptyFieldList() throws Exception {
		User athlete = newAthlete("merge-controller-empty-fields@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[],\"null_policy\":\"overwrite\"}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isBadRequest());
	}

	/** Issue #648: the merge dialog's preview sends hide_source for its activity count. One that
	 * can't apply (here: the source is already a duplicate of another activity) is ignored by the
	 * preview rather than failing it; the merge itself still refuses it. */
	@Test
	void previewIgnoresAHideSourceThatCannotApplyButTheMergeStillRefusesIt() throws Exception {
		User athlete = newAthlete("merge-controller-preview-hide@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		Activity elsewhere = newActivity(athlete, "Elsewhere");
		source.setPrimaryActivity(elsewhere);
		activityRepository.save(source);
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"name\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"hide_source\":true";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body + ",\"preview\":true}"))
				.andExpect(status().isOk());
		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body + "}"))
				.andExpect(status().isBadRequest());
	}

	/** Issue #648: the count with the source hidden comes from the same query with the source left
	 * out - so a source dated before the target, which isn't counted at all, takes nothing off. */
	@Test
	void hidingASourceDatedBeforeTheTargetLeavesTheCountUnchanged() throws Exception {
		User athlete = newAthlete("merge-controller-hide-count-earlier@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Earlier");
		source.setStartDate(START.minus(java.time.Duration.ofDays(3)));
		activityRepository.save(source);
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"name\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"preview\":true}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.threshold_rebuild_activity_count").value(1))
				.andExpect(jsonPath("$.threshold_rebuild_activity_count_hiding_source").value(1));
	}

	/** Issue #648: an attach preview attaches nothing, but still reports how many activities the
	 * real attach's rebuild would re-rate when it would auto-swap the primary stream - and none when
	 * it wouldn't (no swap, no rebuild). */
	@Test
	void attachPreviewCountsTheRebuildOnlyWhenTheAttachWouldSwapThePrimaryStream() throws Exception {
		User athlete = newAthlete("merge-controller-attach-preview-count@example.cc");
		athlete.setHrSource(HrSource.STRAP);
		athlete = userRepository.save(athlete);
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		addHeartrateRecords(target, 10, 140);
		addHeartrateRecords(source, 10, 150);
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"heartrate\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"preview\":true,"
				+ "\"copy_mode\":\"attach\",\"source_kind\":\"%s\"}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body.formatted("strap")))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.merge_id").doesNotExist())
				// The target and the (unhidden) source, both on the target's date.
				.andExpect(jsonPath("$.threshold_rebuild_activity_count").value(2));
		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body.formatted("wrist")))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.threshold_rebuild_activity_count").doesNotExist());
	}

	private String attachHeartrate(User athlete, Activity target, Activity source, String sourceKind, boolean hide,
			boolean preview) throws Exception {
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"heartrate\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"preview\":" + preview + ","
				+ "\"hide_source\":" + hide + ",\"copy_mode\":\"attach\",\"source_kind\":\"" + sourceKind + "\"}";
		return mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge")
						.header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andReturn().getResponse().getContentAsString();
	}

	private Activity[] heartratePair(User athlete) {
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		addHeartrateRecords(target, 10, 140);
		addHeartrateRecords(source, 10, 150);
		return new Activity[] {target, source};
	}

	/** Issue #648 review: an attach preview with hide_source reports the count with the source
	 * hidden - with or without the swap - not the unhidden count. */
	@Test
	void attachPreviewWithHideSourceReportsTheCountWithTheSourceHidden() throws Exception {
		User athlete = newAthlete("merge-controller-attach-preview-hide@example.cc");
		athlete.setHrSource(HrSource.STRAP);
		athlete = userRepository.save(athlete);
		Activity[] pair = heartratePair(athlete);

		String swapping = attachHeartrate(athlete, pair[0], pair[1], "strap", true, true);
		String notSwapping = attachHeartrate(athlete, pair[0], pair[1], "wrist", true, true);

		assertThat(com.jayway.jsonpath.JsonPath.<Integer>read(swapping, "$.threshold_rebuild_activity_count")).isEqualTo(1);
		assertThat(com.jayway.jsonpath.JsonPath.<Integer>read(swapping, "$.threshold_rebuild_activity_count_hiding_source")).isEqualTo(1);
		assertThat(com.jayway.jsonpath.JsonPath.<Integer>read(notSwapping, "$.threshold_rebuild_activity_count")).isEqualTo(1);
	}

	/** Issue #648 review (pre-existing): hiding the source takes its best efforts out of its sport's
	 * ledger, so an attach that hides it rebuilds that sport even without a swap. */
	@Test
	void attachThatHidesTheSourceWithoutASwapStillQueuesItsSportsRebuild() throws Exception {
		User athlete = newAthlete("merge-controller-attach-hide-no-swap@example.cc");
		athlete.setHrSource(HrSource.STRAP);
		athlete = userRepository.save(athlete);
		Activity[] pair = heartratePair(athlete);

		String hidden = attachHeartrate(athlete, pair[0], pair[1], "wrist", true, false);

		assertThat(com.jayway.jsonpath.JsonPath.<String>read(hidden, "$.threshold_rebuild")).isEqualTo("queued");
		String jobId = com.jayway.jsonpath.JsonPath.read(hidden, "$.threshold_rebuild_job_id");
		assertThat(jobRepository.findById(jobId).orElseThrow().getFields()).containsExactly("ftp");
	}

	@Test
	void attachWithoutASwapOrAHideNeedsNoRebuild() throws Exception {
		User athlete = newAthlete("merge-controller-attach-no-rebuild@example.cc");
		athlete.setHrSource(HrSource.STRAP);
		athlete = userRepository.save(athlete);
		Activity[] pair = heartratePair(athlete);

		String plain = attachHeartrate(athlete, pair[0], pair[1], "wrist", false, false);

		assertThat(com.jayway.jsonpath.JsonPath.<String>read(plain, "$.threshold_rebuild")).isEqualTo("not_needed");
	}

	@Test
	void mergeWithAttachCopyModeAndHeartrateFieldCreatesASourceAndAutoSwapsWhenSourceKindMatches() throws Exception {
		User athlete = newAthlete("merge-controller-attach-heartrate@example.cc");
		athlete.setHrSource(HrSource.STRAP);
		athlete = userRepository.save(athlete);
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		addHeartrateRecords(target, 10, 140);
		addHeartrateRecords(source, 10, 150);
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"heartrate\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"preview\":false,"
				+ "\"copy_mode\":\"attach\",\"source_kind\":\"strap\"}";

		// Issue #542: an attach now records a Merge row too, so it can be found/undone.
		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.merge_id").exists())
				.andExpect(jsonPath("$.attached_source_id").exists());

		Activity reloaded = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(reloaded.getHrSource()).isEqualTo(HrSource.STRAP);
	}

	@Test
	void mergeWithAttachCopyModeRejectsAFieldOutsideTheWhitelist() throws Exception {
		User athlete = newAthlete("merge-controller-attach-bad-field@example.cc");
		Activity target = newActivity(athlete, "Target");
		Activity source = newActivity(athlete, "Source");
		String body = "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"altitude\"],"
				+ "\"null_policy\":\"keep_original\",\"offset_seconds\":0,\"preview\":false,"
				+ "\"copy_mode\":\"attach\"}";

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isBadRequest());
	}
}
