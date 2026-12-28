package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.PowerFallback;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.athletes.dto.ThresholdRebuildJobResponse;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Deque;
import java.util.EnumSet;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

/**
 * Runs the athlete-wide threshold-ledger/TSS rebuild ({@link
 * ActivityService#recomputeAfterDuplicateChange}) as a {@link ThresholdRebuildJob} after the
 * change that needs it has committed, instead of inside that change's request.
 *
 * <p>Why: a merge used to run this rebuild synchronously. From an activity months old it re-reads
 * every later activity's streams, which took about two minutes on staging - past CloudFront's
 * 120s origin timeout - so the merge committed but the browser got a 504. Now the merge commits
 * in seconds and returns the job id; the client either moves on or polls {@code GET
 * /v1/athletes/{id}/threshold-rebuild-jobs/{job_id}} to show a progress bar.
 *
 * <p>Jobs for one athlete run one at a time, in the order they were dispatched, on one worker, and
 * at most {@link #MAX_CONCURRENT_JOBS} athletes' jobs run at once overall - so one athlete's
 * queued merges can't take every worker while another athlete's job waits.
 *
 * <p>The rebuild takes {@link AthleteRebuildLock} first, so it never overlaps any other rewrite of
 * the same athlete's ledgers or TSS (a manual rebuild, an unmerge's or duplicate change's inline
 * cascade, or this same job run by another instance) - it waits for one already running, and
 * those wait briefly for it, then fail with a 409. It holds the lock for its whole run, across the
 * ledger transaction and the TSS batches (see {@link #execute}), and only once it holds it does it
 * re-read the job and mark it processing. So a job run twice - every instance resumes unfinished
 * jobs at startup, including, in a rolling deploy, one the old instance is still running - waits
 * for the first run, finds the job ready, and does nothing: no progress bar reset to zero and no
 * second rebuild. A job a restart left queued/processing (the lock goes with the old process's
 * connection) is picked up again and rebuilt from the start.
 *
 * <p>{@code cadence.threshold-rebuild-jobs.inline=true} runs each job on the committing thread
 * instead of in the background - for tests that assert on the rebuild's effects straight after
 * the call that queued it. Mirrors backend's athletes/threshold_rebuild.py.
 */
@Service
public class ThresholdRebuildJobService {

	private static final Logger log = LoggerFactory.getLogger(ThresholdRebuildJobService.class);

	/** Progress rows are written at most this often (plus on every phase change and at the end
	 * of each phase), so a rebuild over thousands of activities isn't also thousands of commits. */
	private static final long PROGRESS_WRITE_INTERVAL_MS = 1000;

	/** At most this many jobs run at once; the rest wait their turn. Each running job holds two
	 * database connections - the rebuild lock's own, which its progress writes also go through,
	 * and one for whichever transaction is open - so an unbounded number (say, every job a restart
	 * left unfinished, resumed together) could drain Hikari's pool (10 by default) and stall
	 * ordinary requests. */
	static final int MAX_CONCURRENT_JOBS = 2;

	/** Activities re-rated per transaction - small enough that a merge made meanwhile, which
	 * writes its own target's row, never waits long behind the job's row locks. */
	static final int TSS_BATCH_SIZE = 50;

	/** How long a job waits for the athlete's rebuild lock before handing its worker back and
	 * trying again {@link #LOCK_RETRY_DELAY_SECONDS} later - not the 30 minutes other background
	 * work waits: with {@link #MAX_CONCURRENT_JOBS} workers, two jobs blocked that long would stop
	 * every other athlete's. As Django's LOCK_WAIT_SECONDS. */
	static final Duration LOCK_WAIT = Duration.ofSeconds(30);

	/** A job that gave up waiting for the athlete's rebuild lock is tried again after this. */
	static final long LOCK_RETRY_DELAY_SECONDS = 60;

	/** ...but not once it is this old: by then the lock is held by something stuck (or leaked),
	 * not a rebuild that will finish, so the job is marked failed rather than retried forever. */
	static final Duration LOCK_RETRY_DEADLINE = Duration.ofHours(2);

	/** Shown to the athlete; the real cause is logged. An exception message can carry SQL or
	 * internal ids, so it isn't passed through. */
	static final String FAILURE_MESSAGE = "The rebuild failed. Run it again from Preferences > Best efforts.";

	private final ThresholdRebuildJobRepository jobRepository;
	private final UserRepository userRepository;
	private final ActivityService activityService;
	private final ActivityRepository activityRepository;
	private final TssRecomputeService tssRecomputeService;
	private final AthleteRebuildLock rebuildLock;
	private final TransactionTemplate newTransaction;
	private final boolean inline;
	private final Executor executor = Executors.newFixedThreadPool(MAX_CONCURRENT_JOBS,
			Thread.ofVirtual().name("threshold-rebuild-", 0).factory());
	/** Job ids waiting, per athlete. An athlete has an entry exactly while a worker is draining
	 * their jobs, so each athlete occupies at most one worker. Guarded by itself. */
	private final Map<String, Deque<String>> pendingByAthlete = new HashMap<>();

	public ThresholdRebuildJobService(ThresholdRebuildJobRepository jobRepository, UserRepository userRepository,
			ActivityService activityService, ActivityRepository activityRepository,
			TssRecomputeService tssRecomputeService, AthleteRebuildLock rebuildLock,
			PlatformTransactionManager transactionManager,
			@Value("${cadence.threshold-rebuild-jobs.inline:false}") boolean inline) {
		this.jobRepository = jobRepository;
		this.userRepository = userRepository;
		this.activityService = activityService;
		this.activityRepository = activityRepository;
		this.tssRecomputeService = tssRecomputeService;
		this.rebuildLock = rebuildLock;
		this.newTransaction = new TransactionTemplate(transactionManager);
		// REQUIRES_NEW: a job dispatched inline runs from an afterCommit callback, where the
		// committed transaction's resources are still bound - a plain REQUIRED would join it and
		// its writes would never be committed.
		this.newTransaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
		this.inline = inline;
	}

	/** {@link #queue}, in a transaction of its own, for a caller whose own transaction must not
	 * fail because queuing did (issue #653: a post-upload step, the batch finalizer). Queued in
	 * the caller's transaction, a failed save would mark it rollback-only - the caller's catch
	 * would swallow the exception, then its commit would throw UnexpectedRollbackException anyway.
	 * Here a failure rolls back only the job's insert and reaches the caller as the exception. The
	 * job starts once this inner transaction commits, so only use it where everything the rebuild
	 * reads has already been committed. */
	public ThresholdRebuildJob queueInOwnTransaction(User athlete, Activity activity, Set<ThresholdField> fields,
			LocalDate fromDate) {
		if (fields.isEmpty()) {
			// queue() would queue nothing; don't open a transaction just to find that out.
			return null;
		}
		return newTransaction.execute(status -> queue(athlete, activity, fields, fromDate));
	}

	/** Records a queued rebuild of {@code fields} from {@code fromDate} for {@code athlete}, and
	 * starts it once the caller's transaction commits (straight away if there is none). Returns
	 * null, queuing nothing, when {@code fields} is empty - the rebuild would be a no-op. */
	public ThresholdRebuildJob queue(User athlete, Activity activity, Set<ThresholdField> fields, LocalDate fromDate) {
		if (fields.isEmpty()) {
			return null;
		}
		ThresholdRebuildJob job = new ThresholdRebuildJob();
		job.setAthlete(athlete);
		job.setActivity(activity);
		// ThresholdField's declaration order - the order recomputeAfterDuplicateChange rebuilds in.
		job.setFields(Arrays.stream(ThresholdField.values()).filter(fields::contains)
				.map(ThresholdField::wireValue).toList());
		job.setFromDate(fromDate);
		job = jobRepository.save(job);

		String jobId = job.getId();
		String athleteId = athlete.getId();
		if (TransactionSynchronizationManager.isSynchronizationActive()) {
			TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
				@Override
				public void afterCommit() {
					dispatch(jobId, athleteId);
				}
			});
		}
		else {
			dispatch(jobId, athleteId);
		}
		return job;
	}

	@Transactional(readOnly = true)
	public ThresholdRebuildJobResponse getJob(String athleteId, String jobId) {
		return jobRepository.findByIdAndAthleteId(jobId, athleteId).map(ThresholdRebuildJobResponse::from)
				.orElseThrow(() -> new NotFoundException("No such threshold rebuild job."));
	}

	/** Restarts every job a previous process left unfinished. Skipped in inline mode, where there
	 * is no background work to lose and a test database can hold other tests' leftovers. A job
	 * another live instance is still running is dispatched too, harmlessly: the run waits for that
	 * instance's rebuild lock, then finds the job finished (see the class comment). */
	@EventListener(ApplicationReadyEvent.class)
	public void resumeUnfinishedOnStartup() {
		if (!inline) {
			resumeUnfinished();
		}
	}

	void resumeUnfinished() {
		List<ThresholdRebuildJob> unfinished = jobRepository.findByStatusInOrderByCreatedAt(
				EnumSet.of(ThresholdRebuildJobStatus.QUEUED, ThresholdRebuildJobStatus.PROCESSING));
		for (ThresholdRebuildJob job : unfinished) {
			log.info("Resuming threshold rebuild job {} left {} by a previous run", job.getId(),
					job.getStatus().wireValue());
			dispatch(job.getId(), job.getAthlete().getId());
		}
	}

	private void dispatch(String jobId, String athleteId) {
		if (inline) {
			execute(jobId, athleteId);
			return;
		}
		synchronized (pendingByAthlete) {
			Deque<String> pending = pendingByAthlete.get(athleteId);
			if (pending != null) {
				// A worker is already draining this athlete's jobs; it will get to this one.
				pending.add(jobId);
				return;
			}
			pending = new ArrayDeque<>();
			pending.add(jobId);
			pendingByAthlete.put(athleteId, pending);
		}
		try {
			executor.execute(() -> drain(athleteId));
		}
		catch (RuntimeException e) {
			// Not started: without this the athlete's entry would stay, and every later job for them
			// would queue behind a worker that doesn't exist. The jobs stay queued for the next
			// startup's resume.
			log.error("Could not start a worker for athlete {}'s threshold rebuild jobs", athleteId, e);
			synchronized (pendingByAthlete) {
				pendingByAthlete.remove(athleteId);
			}
		}
	}

	private void drain(String athleteId) {
		boolean drained = false;
		try {
			while (true) {
				String jobId;
				synchronized (pendingByAthlete) {
					jobId = pendingByAthlete.get(athleteId).poll();
					if (jobId == null) {
						pendingByAthlete.remove(athleteId);
						drained = true;
						return;
					}
				}
				try {
					execute(jobId, athleteId);
				}
				catch (Throwable e) {
					// execute() handles its own failures; this is for one that slipped past, so the
					// athlete's next job still runs.
					log.error("Threshold rebuild job {} escaped its error handling", jobId, e);
					markFailed(jobId);
				}
			}
		}
		finally {
			if (!drained) {
				// Left the loop some other way: don't strand later jobs for this athlete behind an
				// entry nobody is draining.
				synchronized (pendingByAthlete) {
					pendingByAthlete.remove(athleteId);
				}
			}
		}
	}

	/** Runs one job on the calling thread. */
	void run(String jobId) {
		String athleteId = newTransaction.execute(status -> jobRepository.findById(jobId)
				.map(job -> job.getAthlete().getId()).orElse(null));
		if (athleteId != null) {
			execute(jobId, athleteId);
		}
	}

	private record Claimed(Set<ThresholdField> fields, LocalDate fromDate) {
	}

	/** Doesn't throw, so one failed job doesn't stop a worker draining the athlete's next (drain
	 * backstops it anyway).
	 *
	 * <p>Holds the athlete's rebuild lock for the whole run (a session-level lock - see {@link
	 * AthleteRebuildLock#holdForThread}), taken before the job is even looked at. The ledgers are
	 * rebuilt and committed in one transaction, then TSS is re-rated in transactions of {@link
	 * #TSS_BATCH_SIZE} activities, so no activity row stays locked for more than a batch: a merge
	 * made meanwhile, which writes its own target's row, waits a moment at most rather than for
	 * the whole job (and so isn't a 504 again). A failure part-way leaves the rebuilt ledgers and
	 * the batches done so far in place; the job is marked failed and the athlete is told to
	 * rebuild from Preferences. */
	private void execute(String jobId, String athleteId) {
		long startedNanos = System.nanoTime();
		AthleteRebuildLock.Hold hold;
		try {
			// Waits out any other rewrite of this athlete's ledgers - including this same job, run
			// by another instance.
			hold = rebuildLock.holdForThread(athleteId, LOCK_WAIT);
		}
		catch (ConflictException e) {
			// Another rebuild held the lock for the whole wait - most likely this same job, still
			// running on another instance. Not failed (that would contradict the run still going)
			// and not dropped (it may just have been a long manual rebuild): tried again shortly.
			log.warn("Threshold rebuild job {} gave up waiting for athlete {}'s rebuild lock; retrying in {}s", jobId,
					athleteId, LOCK_RETRY_DELAY_SECONDS);
			try {
				retryLater(jobId, athleteId);
			}
			catch (Throwable retryFailure) {
				// A database error while rescheduling: the job is failed rather than left queued
				// with nothing to run it.
				log.error("Threshold rebuild job {} could not be rescheduled", jobId, retryFailure);
				markFailed(jobId);
			}
			return;
		}
		catch (Throwable e) {
			log.error("Threshold rebuild job {} could not take the rebuild lock", jobId, e);
			markFailed(jobId);
			return;
		}
		try (hold) {
			ThresholdRebuildJobStatus current = newTransaction.execute(
					status -> jobRepository.findStatusById(jobId).orElse(null));
			if (current == null || current.isFinished()) {
				return;
			}
			Claimed claimed = claim(jobId);
			log.info("Threshold rebuild job {} started: athlete {}, fields {}, from {}", jobId, athleteId,
					claimed.fields(), claimed.fromDate());
			ProgressWriter progress = new ProgressWriter(jobId, hold);
			PowerFallback fallbackBefore = newTransaction.execute(status -> {
				User athlete = userRepository.findById(athleteId)
						.orElseThrow(() -> new NotFoundException("No such athlete."));
				return activityService.rebuildLedgers(athlete, claimed.fields(), claimed.fromDate(), progress);
			});
			rerateTssInBatches(athleteId, claimed.fromDate(), fallbackBefore, progress);
			newTransaction.executeWithoutResult(status -> jobRepository.markFinished(jobId,
					ThresholdRebuildJobStatus.READY, "", Instant.now()));
			log.info("Threshold rebuild job {} finished in {} ms", jobId, elapsedMillis(startedNanos));
		}
		catch (Throwable e) {
			// Throwable, not just RuntimeException: an Error (out of memory, say) would otherwise
			// leave the job processing forever, with the frontend still polling it.
			log.error("Threshold rebuild job {} failed after {} ms", jobId, elapsedMillis(startedNanos), e);
			markFailed(jobId);
		}
	}

	/** The TSS half of the rebuild, {@link #TSS_BATCH_SIZE} activities per transaction - the
	 * activities TssRecomputeService.recomputeForAthleteFromWithProgress re-rates, in date order.
	 * The rebuild lock is held by the caller throughout. {@code fromDate} is never null: the
	 * job's from_date column is NOT NULL, as Django's. Each batch applies the candidate criteria
	 * again, so an activity hidden as a duplicate since the ids were read is left alone. */
	private void rerateTssInBatches(String athleteId, LocalDate fromDate, PowerFallback fallbackBefore, ProgressWriter progress) {
		Instant start = fromDate.atStartOfDay(ZoneOffset.UTC).toInstant();
		List<String> ids = newTransaction.execute(
				status -> activityRepository.findRecomputeCandidateIdsAfter(athleteId, start, fallbackBefore));
		int total = ids.size();
		progress.report("tss", 0, total);
		for (int from = 0; from < total; from += TSS_BATCH_SIZE) {
			List<String> batch = ids.subList(from, Math.min(total, from + TSS_BATCH_SIZE));
			newTransaction.executeWithoutResult(status -> {
				User athlete = userRepository.findById(athleteId)
						.orElseThrow(() -> new NotFoundException("No such athlete."));
				for (Activity activity : activityRepository.findRecomputeCandidatesAfterIn(athleteId, start, fallbackBefore, batch)) {
					if (tssRecomputeService.rate(activity, athlete)) {
						activityRepository.save(activity);
					}
				}
			});
			progress.report("tss", from + batch.size(), total);
		}
	}

	private void retryLater(String jobId, String athleteId) {
		Instant createdAt = newTransaction.execute(status -> jobRepository.findById(jobId)
				.map(ThresholdRebuildJob::getCreatedAt).orElse(null));
		if (createdAt == null) {
			return;
		}
		if (createdAt.isBefore(Instant.now().minus(LOCK_RETRY_DEADLINE))) {
			log.error("Threshold rebuild job {} could not get athlete {}'s rebuild lock within {}; marking it failed",
					jobId, athleteId, LOCK_RETRY_DEADLINE);
			markFailed(jobId);
			return;
		}
		if (inline) {
			// Tests: nothing runs later, and a test that holds the lock wants the job left alone.
			return;
		}
		CompletableFuture.delayedExecutor(LOCK_RETRY_DELAY_SECONDS, TimeUnit.SECONDS)
				.execute(() -> dispatch(jobId, athleteId));
	}

	private static long elapsedMillis(long startedNanos) {
		return (System.nanoTime() - startedNanos) / 1_000_000;
	}

	/** Marks the job processing with its progress reset - in its own transaction, so pollers see
	 * it straight away. */
	private Claimed claim(String jobId) {
		return newTransaction.execute(status -> {
			ThresholdRebuildJob job = jobRepository.findById(jobId).orElseThrow();
			job.setStatus(ThresholdRebuildJobStatus.PROCESSING);
			job.setStartedAt(Instant.now());
			job.setPhase(null);
			job.setProcessedItems(0);
			job.setTotalItems(null);
			Set<ThresholdField> fields = EnumSet.noneOf(ThresholdField.class);
			job.getFields().forEach(field -> fields.add(ThresholdField.fromWireValue(field)));
			return new Claimed(fields, job.getFromDate());
		});
	}

	private void markFailed(String jobId) {
		try {
			newTransaction.executeWithoutResult(tx -> {
				ThresholdRebuildJobStatus current = jobRepository.findStatusById(jobId).orElse(null);
				if (current != null && !current.isFinished()) {
					jobRepository.markFinished(jobId, ThresholdRebuildJobStatus.FAILED, FAILURE_MESSAGE,
							Instant.now());
				}
			});
		}
		catch (Throwable e) {
			log.error("Could not mark threshold rebuild job {} failed", jobId, e);
		}
	}

	/** Writes progress outside the ledger transaction, so a poller sees it while that (much
	 * longer) transaction is still open - through the rebuild lock's connection, which the job
	 * holds anyway, so it needs no third connection. */
	private static final class ProgressWriter implements ActivityService.RebuildProgress {

		private static final String SQL =
				"update threshold_rebuild_job set phase = ?, processed_items = ?, total_items = ? where id = ?";

		private final String jobId;
		private final AthleteRebuildLock.Hold hold;
		private String lastPhase;
		private long lastWriteMillis;

		ProgressWriter(String jobId, AthleteRebuildLock.Hold hold) {
			this.jobId = jobId;
			this.hold = hold;
		}

		@Override
		public void report(String phase, int current, int total) {
			long now = System.currentTimeMillis();
			boolean phaseChanged = !phase.equals(lastPhase);
			if (!phaseChanged && current < total && now - lastWriteMillis < PROGRESS_WRITE_INTERVAL_MS) {
				return;
			}
			lastPhase = phase;
			lastWriteMillis = now;
			try {
				hold.update(SQL, phase, current, total, jobId);
			}
			catch (RuntimeException e) {
				// Progress is only for the progress bar: a failed write is skipped, not allowed to
				// fail a rebuild minutes in.
				log.warn("Could not record threshold rebuild job {}'s progress", jobId, e);
			}
		}
	}
}
