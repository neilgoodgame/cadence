package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.jayway.jsonpath.JsonPath;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import javax.sql.DataSource;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.transaction.PlatformTransactionManager;

/**
 * The merge endpoint's {@code threshold_rebuild} option and the job it queues. Integration tests
 * run jobs inline (see {@code IntegrationTest}), so a queued job is already finished when the
 * merge returns; the background path is covered by constructing the service with inline=false.
 */
@AutoConfigureMockMvc
class ThresholdRebuildJobIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-03-01T09:00:00Z");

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
	private ThresholdRebuildJobRepository jobRepository;
	@Autowired
	private ThresholdRebuildJobService inlineJobService;
	@Autowired
	private ActivityService activityService;
	@Autowired
	private TssRecomputeService tssRecomputeService;
	@Autowired
	private PlatformTransactionManager transactionManager;
	@Autowired
	private AthleteRebuildLock rebuildLock;
	@Autowired
	private DataSource dataSource;

	private ThresholdRebuildJobService backgroundService() {
		return new ThresholdRebuildJobService(jobRepository, userRepository, activityService, activityRepository,
				tssRecomputeService, rebuildLock, transactionManager, false);
	}

	/** Holds the athlete's rebuild lock on a connection of the test's own, as another instance's
	 * running rebuild would. */
	private Connection holdRebuildLock(User athlete) throws Exception {
		Connection connection = dataSource.getConnection();
		try (PreparedStatement statement = connection.prepareStatement("select pg_advisory_lock(hashtextextended(?, 0))")) {
			statement.setString(1, "threshold-rebuild:" + athlete.getId());
			statement.execute();
		}
		return connection;
	}

	private void releaseRebuildLock(Connection connection, User athlete) throws Exception {
		try (PreparedStatement statement = connection.prepareStatement("select pg_advisory_unlock(hashtextextended(?, 0))")) {
			statement.setString(1, "threshold-rebuild:" + athlete.getId());
			statement.execute();
		}
		connection.close();
	}

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Rebuild Job Test");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, Sport sport, String name) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(sport);
		activity.setName(name);
		activity.setStartDate(START);
		activity = activityRepository.save(activity);
		for (int t = 0; t < 10; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(200 + t);
			record.setCadence(85);
			recordRepository.save(record);
		}
		return activity;
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService.create(user,
				new CreateAccessTokenRequest("rebuild-job-test", List.of("activities:read", "activities:write"), null,
						null), Set.of()).secret();
	}

	private String mergeBody(Activity source, String thresholdRebuild) {
		return "{\"source_id\":\"" + source.getId() + "\",\"fields\":[\"power\"],\"null_policy\":\"keep_original\","
				+ "\"offset_seconds\":0" + (thresholdRebuild == null ? "" : ",\"threshold_rebuild\":\"" + thresholdRebuild + "\"")
				+ "}";
	}

	private String merge(User athlete, Activity target, Activity source, String thresholdRebuild) throws Exception {
		return mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge")
						.header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
						.content(mergeBody(source, thresholdRebuild)))
				.andExpect(status().isOk())
				.andReturn().getResponse().getContentAsString();
	}

	private long jobCountFor(User athlete) {
		return jobRepository.findAll().stream().filter(job -> job.getAthlete().getId().equals(athlete.getId())).count();
	}

	@Test
	void mergeQueuesTheRebuildByDefaultAndTheJobReportsItsOutcome() throws Exception {
		User athlete = newAthlete("rebuild-job-default@example.cc");
		Activity target = newActivity(athlete, Sport.BIKE, "Target");
		Activity source = newActivity(athlete, Sport.BIKE, "Source");

		String response = merge(athlete, target, source, null);
		assertThat((String) JsonPath.read(response, "$.threshold_rebuild")).isEqualTo("queued");
		assertThat((Integer) JsonPath.read(response, "$.threshold_rebuild_activity_count")).isEqualTo(2);
		// The source would drop out if it were hidden too - what the dialog's hide checkbox shows.
		assertThat((Integer) JsonPath.read(response, "$.threshold_rebuild_activity_count_hiding_source")).isEqualTo(1);
		String jobId = JsonPath.read(response, "$.threshold_rebuild_job_id");
		assertThat(jobId).startsWith("trb_");

		mockMvc.perform(get("/v1/athletes/" + athlete.getId() + "/threshold-rebuild-jobs/" + jobId)
						.header("Authorization", bearer(athlete)))
				.andExpect(status().isOk())
				.andExpect(header().doesNotExist("Retry-After"))
				.andExpect(jsonPath("$.status").value("ready"))
				.andExpect(jsonPath("$.fields[0]").value("ftp"))
				.andExpect(jsonPath("$.activity_id").value(target.getId()))
				.andExpect(jsonPath("$.from_date").value("2026-03-01"))
				.andExpect(jsonPath("$.phase").value("tss"))
				.andExpect(jsonPath("$.error_message").value(""))
				.andExpect(jsonPath("$.completed_at").exists());
	}

	@Test
	void skipSavesTheMergeWithoutQueuingAJob() throws Exception {
		User athlete = newAthlete("rebuild-job-skip@example.cc");
		Activity target = newActivity(athlete, Sport.BIKE, "Target");
		Activity source = newActivity(athlete, Sport.BIKE, "Source");

		String response = merge(athlete, target, source, "skip");

		assertThat((String) JsonPath.read(response, "$.merge_id")).isNotNull();
		assertThat((String) JsonPath.read(response, "$.threshold_rebuild")).isEqualTo("skipped");
		assertThat((Object) JsonPath.read(response, "$.threshold_rebuild_job_id")).isNull();
		assertThat(jobCountFor(athlete)).isZero();
		// The target's own stats are still re-derived straight away.
		assertThat(activityRepository.findById(target.getId()).orElseThrow().getAvgPower()).isNotNull();
	}

	@Test
	void aMergeOfSportsWithNoThresholdNeedsNoRebuild() throws Exception {
		User athlete = newAthlete("rebuild-job-not-needed@example.cc");
		Activity target = newActivity(athlete, Sport.SWIM, "Target");
		Activity source = newActivity(athlete, Sport.SWIM, "Source");

		String response = merge(athlete, target, source, null);

		assertThat((String) JsonPath.read(response, "$.threshold_rebuild")).isEqualTo("not_needed");
		assertThat((Object) JsonPath.read(response, "$.threshold_rebuild_activity_count")).isNull();
		assertThat(jobCountFor(athlete)).isZero();
	}

	@Test
	void previewReportsNoRebuildAndQueuesNothing() throws Exception {
		User athlete = newAthlete("rebuild-job-preview@example.cc");
		Activity target = newActivity(athlete, Sport.BIKE, "Target");
		Activity source = newActivity(athlete, Sport.BIKE, "Source");
		// Before the target's date, so the rebuild doesn't reach it and it isn't counted.
		Activity earlier = newActivity(athlete, Sport.RUN, "Earlier");
		earlier.setStartDate(START.minus(Duration.ofDays(1)));
		activityRepository.save(earlier);
		String body = mergeBody(source, null).replace("}", ",\"preview\":true}");

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(body))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.threshold_rebuild").doesNotExist())
				// The target and the (unhidden) source, both on the target's date.
				.andExpect(jsonPath("$.threshold_rebuild_activity_count").value(2));
		assertThat(jobCountFor(athlete)).isZero();
	}

	@Test
	void inlineIsNotAcceptedFromTheApi() throws Exception {
		User athlete = newAthlete("rebuild-job-inline-rejected@example.cc");
		Activity target = newActivity(athlete, Sport.BIKE, "Target");
		Activity source = newActivity(athlete, Sport.BIKE, "Source");

		mockMvc.perform(post("/v1/activities/" + target.getId() + "/merge").header("Authorization", bearer(athlete))
						.contentType(MediaType.APPLICATION_JSON).content(mergeBody(source, "inline")))
				.andExpect(status().isBadRequest());
	}

	@Test
	void anotherAthletesJobIsNotFound() throws Exception {
		User owner = newAthlete("rebuild-job-owner@example.cc");
		User other = newAthlete("rebuild-job-other@example.cc");
		Activity target = newActivity(owner, Sport.BIKE, "Target");
		Activity source = newActivity(owner, Sport.BIKE, "Source");
		String jobId = JsonPath.read(merge(owner, target, source, null), "$.threshold_rebuild_job_id");

		mockMvc.perform(get("/v1/athletes/" + other.getId() + "/threshold-rebuild-jobs/" + jobId)
						.header("Authorization", bearer(other)))
				.andExpect(status().isNotFound());
	}

	@Test
	void aBackgroundJobRunsAfterQueueReturns() throws Exception {
		User athlete = newAthlete("rebuild-job-background@example.cc");
		Activity activity = newActivity(athlete, Sport.BIKE, "Ride");
		ThresholdRebuildJobService backgroundService = backgroundService();

		String jobId = backgroundService.queue(athlete, activity, EnumSet.of(ThresholdField.FTP),
				LocalDate.of(2026, 3, 1)).getId();

		ThresholdRebuildJob job = awaitFinished(jobId, Duration.ofSeconds(30));
		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		assertThat(job.getStartedAt()).isNotNull();
	}

	@Test
	void resumeRestartsAJobAPreviousProcessLeftUnfinished() {
		User athlete = newAthlete("rebuild-job-resume@example.cc");
		ThresholdRebuildJob orphan = new ThresholdRebuildJob();
		orphan.setAthlete(athlete);
		orphan.setFields(List.of("ftp"));
		orphan.setFromDate(LocalDate.of(2026, 3, 1));
		orphan.setStatus(ThresholdRebuildJobStatus.PROCESSING);
		orphan.setProcessedItems(5);
		orphan = jobRepository.save(orphan);

		inlineJobService.resumeUnfinished();

		ThresholdRebuildJob resumed = jobRepository.findById(orphan.getId()).orElseThrow();
		assertThat(resumed.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		assertThat(resumed.getCompletedAt()).isNotNull();
	}

	@Test
	void oneAthletesQueuedJobsDoNotHoldUpAnotherAthletes() throws Exception {
		User busy = newAthlete("rebuild-job-starve-busy@example.cc");
		User other = newAthlete("rebuild-job-starve-other@example.cc");
		Activity busyActivity = newActivity(busy, Sport.BIKE, "Busy ride");
		Activity otherActivity = newActivity(other, Sport.BIKE, "Other ride");
		ThresholdRebuildJobService service = backgroundService();
		LocalDate from = LocalDate.of(2026, 3, 1);

		Connection held = holdRebuildLock(busy);
		String firstBusy;
		String secondBusy;
		try {
			// Two jobs for the blocked athlete: before #648's review fix they took both workers.
			firstBusy = service.queue(busy, busyActivity, EnumSet.of(ThresholdField.FTP), from).getId();
			secondBusy = service.queue(busy, busyActivity, EnumSet.of(ThresholdField.FTP), from).getId();
			String otherJob = service.queue(other, otherActivity, EnumSet.of(ThresholdField.FTP), from).getId();

			assertThat(awaitFinished(otherJob, Duration.ofSeconds(30)).getStatus())
					.isEqualTo(ThresholdRebuildJobStatus.READY);
			assertThat(jobRepository.findById(firstBusy).orElseThrow().getStatus().isFinished()).isFalse();
		}
		finally {
			releaseRebuildLock(held, busy);
		}
		assertThat(awaitFinished(firstBusy, Duration.ofSeconds(30)).getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		assertThat(awaitFinished(secondBusy, Duration.ofSeconds(30)).getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
	}

	@Test
	void aJobStillRunningElsewhereIsNotResetOrRunTwice() throws Exception {
		// Rolling deploy: the new instance resumes a job the old instance is still running.
		User athlete = newAthlete("rebuild-job-rolling@example.cc");
		ThresholdRebuildJob running = new ThresholdRebuildJob();
		running.setAthlete(athlete);
		running.setFields(List.of("ftp"));
		running.setFromDate(LocalDate.of(2026, 3, 1));
		running.setStatus(ThresholdRebuildJobStatus.PROCESSING);
		running.setPhase("ftp");
		running.setProcessedItems(40);
		running.setTotalItems(100);
		String jobId = jobRepository.save(running).getId();

		Connection held = holdRebuildLock(athlete);
		CompletableFuture<Void> resumed;
		try {
			resumed = CompletableFuture.runAsync(() -> backgroundService().run(jobId));
			Thread.sleep(1000);
			// Waiting for the lock, not resetting the old instance's progress.
			assertThat(resumed).isNotDone();
			assertThat(jobRepository.findById(jobId).orElseThrow().getProcessedItems()).isEqualTo(40);
			// The old instance finishes.
			ThresholdRebuildJob finished = jobRepository.findById(jobId).orElseThrow();
			finished.setStatus(ThresholdRebuildJobStatus.READY);
			finished.setProcessedItems(100);
			jobRepository.save(finished);
		}
		finally {
			releaseRebuildLock(held, athlete);
		}
		resumed.get(10, TimeUnit.SECONDS);

		ThresholdRebuildJob after = jobRepository.findById(jobId).orElseThrow();
		assertThat(after.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		assertThat(after.getProcessedItems()).isEqualTo(100);
	}

	private ThresholdRebuildJob awaitFinished(String jobId, Duration timeout) throws InterruptedException {
		Instant deadline = Instant.now().plus(timeout);
		while (Instant.now().isBefore(deadline)) {
			ThresholdRebuildJob job = jobRepository.findById(jobId).orElseThrow();
			if (job.getStatus().isFinished()) {
				return job;
			}
			Thread.sleep(100);
		}
		throw new AssertionError("Job " + jobId + " did not finish within " + timeout);
	}
}
