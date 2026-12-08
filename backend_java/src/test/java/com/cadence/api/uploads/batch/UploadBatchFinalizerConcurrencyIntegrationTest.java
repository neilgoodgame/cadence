package com.cadence.api.uploads.batch;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.doAnswer;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.OverlapAction;
import com.cadence.api.athletes.ThresholdRebuildJob;
import com.cadence.api.athletes.ThresholdRebuildJobRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadBatch;
import com.cadence.api.uploads.UploadBatchRepository;
import com.cadence.api.uploads.UploadBatchStatus;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.webhooks.Webhook;
import com.cadence.api.webhooks.WebhookDelivery;
import com.cadence.api.webhooks.WebhookDeliveryRepository;
import com.cadence.api.webhooks.WebhookEvent;
import com.cadence.api.webhooks.WebhookRepository;
import jakarta.persistence.EntityManager;
import jakarta.persistence.PersistenceContext;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;

/**
 * Issue #656: racing {@code maybeFinalize} calls must complete a batch exactly once. Before the
 * conditional-UPDATE claim, two finalizer calls overlapping (the last two children's jobs, a job
 * racing the staging sweep, or a retried call after a completed batch) each queued a
 * ThresholdRebuildJob and each fired upload_batch.completed. These drive the finalizer directly
 * on an already-settled batch - the race is what the fix serializes, not the job pipeline that
 * would normally produce it; the pipeline end to end is covered by
 * {@code RecomputeAfterIngestTimeMarkIntegrationTest}.
 */
class UploadBatchFinalizerConcurrencyIntegrationTest extends IntegrationTest {

	@Autowired
	private UploadBatchFinalizer finalizer;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private UploadBatchRepository uploadBatchRepository;
	@Autowired
	private UploadRepository uploadRepository;
	/** A spy, so the queue-failure test can make the real job INSERT's transaction fail. Spy
	 * calls default to the real repository (findAll below reads through it untouched). */
	@MockitoSpyBean
	private ThresholdRebuildJobRepository rebuildJobRepository;
	@PersistenceContext
	private EntityManager entityManager;
	@Autowired
	private WebhookRepository webhookRepository;
	@Autowired
	private WebhookDeliveryRepository webhookDeliveryRepository;

	private record Fixture(UploadBatch batch, User athlete) {
	}

	/** A settled (READY) marked upload in a PROCESSING batch - everything maybeFinalize needs to
	 * reach the rebuild + event, without running the real job pipeline. Unique literals per test
	 * class instance (the shared integration Postgres doesn't roll back). */
	private Fixture settledMarkedBatch(String tag) {
		User athlete = new User();
		athlete.setEmail(tag + "@example.cc");
		athlete.setName("Race Test User");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);

		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Race " + tag);
		activity.setStartDate(Instant.parse("2026-03-10T08:00:00Z"));
		activity = activityRepository.save(activity);

		UploadBatch batch = new UploadBatch();
		batch.setAthlete(athlete);
		batch.setFilename(tag + ".zip");
		batch = uploadBatchRepository.save(batch);

		Upload upload = new Upload();
		upload.setAthlete(athlete);
		upload.setBatch(batch);
		upload.setFilename("a.fit");
		upload.setFileHash("hash-" + tag);
		upload.setStatus(UploadStatus.READY);
		upload.setActivity(activity);
		upload.setOverlapAction(OverlapAction.MARKED);
		uploadRepository.save(upload);

		return new Fixture(batch, athlete);
	}

	/** A subscription of the athlete's own that would receive upload_batch.completed, so the
	 * delivery rows show exactly how many times the event fired. Port 9 (discard) refuses the
	 * async delivery attempts; only the queued rows are asserted. */
	private Webhook subscribeToBatchCompleted(Fixture fixture) {
		Webhook hook = new Webhook();
		hook.setOwner(fixture.athlete());
		hook.setUrl("http://127.0.0.1:9/" + fixture.batch().getFilename());
		hook.setEvents(List.of(WebhookEvent.UPLOAD_BATCH_COMPLETED));
		hook.setSecret("whsec_concurrency-test");
		return webhookRepository.save(hook);
	}

	private List<ThresholdRebuildJob> rebuildJobsFor(User athlete) {
		return rebuildJobRepository.findAll().stream()
				.filter(job -> job.getAthlete().getId().equals(athlete.getId())).toList();
	}

	private List<WebhookDelivery> deliveriesFor(Webhook hook) {
		return webhookDeliveryRepository.findAll().stream()
				.filter(delivery -> delivery.getWebhook().getId().equals(hook.getId())
						&& WebhookEvent.UPLOAD_BATCH_COMPLETED.equals(delivery.getEvent()))
				.toList();
	}

	@Test
	void twoConcurrentFinalizeCallsCompleteTheBatchExactlyOnce() throws Exception {
		Fixture fixture = settledMarkedBatch("finalize-race-duel");
		Webhook hook = subscribeToBatchCompleted(fixture);

		// Both threads sit at the barrier until the other is inside finalize too, then both run
		// the full check-then-claim. Whether they truly overlap inside the race window is
		// scheduling luck - a forced-overlap version pinning both threads inside the pending-count
		// query was tried first, but a Mockito spy of the repository interface can't call through
		// to the real query, and forcing the answer without the real query would test the test.
		// The asserted outcome is correct under any interleaving, which is what the claim buys.
		// This test exercises the real-Postgres path; the deterministic proof of the losing branch
		// is UploadBatchFinalizerTest's aCallThatLosesTheClaimDoesNothingAtAll plus the Django
		// sequential double-finalize test (backend/uploads/tests/test_finalize_batch.py).
		CyclicBarrier barrier = new CyclicBarrier(2);
		ExecutorService pool = Executors.newFixedThreadPool(2);
		try {
			List<Future<?>> futures = new ArrayList<>();
			for (int call = 0; call < 2; call++) {
				futures.add(pool.submit(() -> {
					barrier.await(30, TimeUnit.SECONDS);
					finalizer.maybeFinalize(fixture.batch().getId());
					return null;
				}));
			}
			for (Future<?> future : futures) {
				future.get(60, TimeUnit.SECONDS);
			}
		} finally {
			pool.shutdownNow();
		}

		UploadBatch settled = uploadBatchRepository.findById(fixture.batch().getId()).orElseThrow();
		assertThat(settled.getStatus()).isEqualTo(UploadBatchStatus.COMPLETED);
		assertThat(rebuildJobsFor(fixture.athlete())).hasSize(1);
		assertThat(deliveriesFor(hook)).hasSize(1);
	}

	@Test
	void aSecondFinalizeAfterTheBatchCompletedQueuesAndFiresNothingMore() {
		Fixture fixture = settledMarkedBatch("finalize-race-sequential");
		Webhook hook = subscribeToBatchCompleted(fixture);

		finalizer.maybeFinalize(fixture.batch().getId());
		UploadBatch first = uploadBatchRepository.findById(fixture.batch().getId()).orElseThrow();
		Instant completedAt = first.getCompletedAt();

		finalizer.maybeFinalize(fixture.batch().getId());

		UploadBatch settled = uploadBatchRepository.findById(fixture.batch().getId()).orElseThrow();
		assertThat(settled.getStatus()).isEqualTo(UploadBatchStatus.COMPLETED);
		// The loser claim matches no row, so it never reaches the queueing or the event - and
		// the first call's completedAt survives untouched (the claim writes it, nothing else does).
		assertThat(settled.getCompletedAt()).isEqualTo(completedAt);
		assertThat(rebuildJobsFor(fixture.athlete())).hasSize(1);
		assertThat(deliveriesFor(hook)).hasSize(1);
	}

	/**
	 * Issue #656 review: a failed job INSERT must not take the batch completion down with it.
	 * Queued in the finalizer's own transaction, a save failure marks that transaction
	 * rollback-only (or aborts it outright at the Postgres level): the finalizer's catch
	 * swallows the error and the commit then silently loses the claim - the batch stays
	 * PROCESSING forever. The queue therefore runs in a transaction of its own
	 * (queueInOwnTransaction). This test fails the way a real insert failure fails - the
	 * failing statement runs on the transaction's own connection via the shared EntityManager,
	 * which resolves to whichever transaction is current when the repository call happens. A
	 * plain thrown exception would not poison anything, and the test would pass against the
	 * broken wiring.
	 */
	@Test
	void aQueueFailureStillCompletesTheBatchAndFiresItsWebhook() {
		Fixture fixture = settledMarkedBatch("finalize-queue-failure");
		Webhook hook = subscribeToBatchCompleted(fixture);

		doAnswer(invocation -> {
			entityManager.createNativeQuery("select cadence_test_no_such_fn_656()").getSingleResult();
			return invocation.callRealMethod();
		}).when(rebuildJobRepository).save(any(ThresholdRebuildJob.class));

		assertThatCode(() -> finalizer.maybeFinalize(fixture.batch().getId())).doesNotThrowAnyException();

		UploadBatch settled = uploadBatchRepository.findById(fixture.batch().getId()).orElseThrow();
		// The claim committed without the job: the batch completes, its webhook fires, and the
		// aborted queue transaction leaves no half-written job behind.
		assertThat(settled.getStatus()).isEqualTo(UploadBatchStatus.COMPLETED);
		assertThat(rebuildJobsFor(fixture.athlete())).isEmpty();
		assertThat(deliveriesFor(hook)).hasSize(1);
	}
}
