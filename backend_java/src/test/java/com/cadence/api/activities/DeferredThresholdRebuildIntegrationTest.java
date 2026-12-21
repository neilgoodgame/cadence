package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.hamcrest.Matchers.nullValue;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.athletes.ThresholdRebuildJob;
import com.cadence.api.athletes.ThresholdRebuildJobRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.jayway.jsonpath.JsonPath;
import java.time.Instant;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.transaction.support.TransactionTemplate;

/**
 * Issue #652: unmerge, primary-source swap, detach and stream patch/unpatch/clean queue the
 * athlete-wide threshold-ledger/TSS rebuild as a ThresholdRebuildJob (DeferredThresholdRebuild), as
 * a merge does, instead of running it inside the request. Mirrors backend's
 * activities/tests/test_deferred_rebuild.py.
 */
@AutoConfigureMockMvc
class DeferredThresholdRebuildIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private DeferredThresholdRebuild deferredRebuild;
	@Autowired
	private ActivityPostProcessingService postProcessingService;
	@Autowired
	private ThresholdRebuildJobRepository jobRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;
	@Autowired
	private TransactionTemplate transactionTemplate;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, Instant start) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Run");
		activity.setStartDate(start);
		activity = activityRepository.save(activity);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < 300; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), start.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setHeartrate(t >= 100 && t < 110 ? 200 : 130);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return activity;
	}

	private List<ThresholdRebuildJob> jobsFor(User athlete) {
		return jobRepository.findAll().stream().filter(j -> j.getAthlete().getId().equals(athlete.getId())).toList();
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("deferred-rebuild-test",
						List.of("activities:read", "activities:write"), null, null), Set.of())
				.secret();
	}

	@Test
	void aStreamCleanQueuesOneRebuildJobAndAPreviewQueuesNone() throws Exception {
		User athlete = newAthlete("java-deferred-rebuild-clean@example.cc");
		// Issue #732: heart rate only reaches a threshold ledger through the decay load, and only
		// for an activity without usable power - which is what newActivity makes.
		athlete.setThresholdDecayEnabled(true);
		athlete.setLthr(165);
		athlete = userRepository.save(athlete);
		Activity activity = newActivity(athlete, START);
		String token = bearer(athlete);
		String clean = "/v1/activities/" + activity.getId() + "/streams/clean";

		mockMvc.perform(post(clean).header("Authorization", token).contentType(MediaType.APPLICATION_JSON)
				.content("{\"field\":\"heartrate\",\"segments\":[[100,109]],\"preview\":true}"))
				.andExpect(status().isOk()).andExpect(jsonPath("$.threshold_rebuild").value(nullValue()))
				.andExpect(jsonPath("$.threshold_rebuild_job_id").value(nullValue()));
		assertThat(jobsFor(athlete)).isEmpty();

		String applied = mockMvc
				.perform(post(clean).header("Authorization", token).contentType(MediaType.APPLICATION_JSON)
						.content("{\"field\":\"heartrate\",\"segments\":[[100,109]]}"))
				.andExpect(status().isOk()).andExpect(jsonPath("$.threshold_rebuild").value("queued"))
				.andReturn().getResponse().getContentAsString();
		String jobId = JsonPath.read(applied, "$.threshold_rebuild_job_id");
		ThresholdRebuildJob job = jobRepository.findById(jobId).orElseThrow();
		assertThat(job.getActivity().getId()).isEqualTo(activity.getId());
		assertThat(job.getFromDate()).isEqualTo(LocalDate.of(2026, 6, 1));
		assertThat(job.getFields()).containsExactly("critical_run_power", "threshold_pace");

		String undone = mockMvc
				.perform(post("/v1/activities/" + activity.getId() + "/streams/unpatch").header("Authorization", token)
						.contentType(MediaType.APPLICATION_JSON).content("{}"))
				.andExpect(status().isOk()).andExpect(jsonPath("$.threshold_rebuild").value("queued"))
				.andReturn().getResponse().getContentAsString();
		assertThat((String) JsonPath.read(undone, "$.threshold_rebuild_job_id")).isNotEqualTo(jobId);
		assertThat(jobsFor(athlete)).hasSize(2);
	}

	@Test
	void severalChangesInOneActionAreOneJobFromTheEarliestDate() {
		// Unmerge re-derives the target and the un-hidden source - one rebuild, not two.
		User athlete = newAthlete("java-deferred-rebuild-coalesce@example.cc");
		Activity later = newActivity(athlete, START);
		Activity earlier = newActivity(athlete, START.minusSeconds(10 * 86400));

		// As an endpoint does: the scope around the action's transaction.
		DeferredThresholdRebuild.Outcome outcome;
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			transactionTemplate.executeWithoutResult(tx -> {
				postProcessingService.recomputeAfterMerge(later.getId());
				postProcessingService.recomputeAfterMerge(earlier.getId());
			});
			outcome = scope.outcome();
		}

		List<ThresholdRebuildJob> jobs = jobsFor(athlete);
		assertThat(jobs).hasSize(1);
		assertThat(outcome.jobId()).isEqualTo(jobs.get(0).getId());
		assertThat(jobs.get(0).getFromDate()).isEqualTo(LocalDate.of(2026, 5, 22));
		assertThat(jobs.get(0).getActivity().getId()).isEqualTo(earlier.getId());
	}

	@Test
	void anActionThatRollsBackQueuesNothing() {
		User athlete = newAthlete("java-deferred-rebuild-rollback@example.cc");
		Activity activity = newActivity(athlete, START);

		assertThatThrownBy(() -> {
			try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
				transactionTemplate.executeWithoutResult(tx -> {
					postProcessingService.recomputeAfterMerge(activity.getId());
					throw new IllegalStateException("the action failed after recording its rebuild");
				});
			}
		}).isInstanceOf(IllegalStateException.class);

		assertThat(jobsFor(athlete)).isEmpty();
	}

	@Test
	void withoutAScopeTheRebuildStillRunsInline() {
		// Internal callers (ingest, batch undo) open no scope: unchanged.
		User athlete = newAthlete("java-deferred-rebuild-inline@example.cc");
		Activity activity = newActivity(athlete, START);

		postProcessingService.recomputeAfterMerge(activity.getId());

		assertThat(jobsFor(athlete)).isEmpty();
	}
}
