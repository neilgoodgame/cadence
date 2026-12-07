package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.athletes.dto.ThresholdRebuildJobResponse;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Deque;
import java.util.EnumSet;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;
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
 * those wait briefly for it, then fail with a 409. Only once it holds the lock does it re-read the
 * job and mark it processing, and it marks the job ready inside the rebuild's own transaction. So
 * a job run twice - every instance resumes unfinished jobs at startup, including, in a rolling
 * deploy, one the old instance is still running - waits for the first run, finds the job ready,
 * and does nothing: no progress bar reset to zero and no second rebuild. A job a restart left
 * queued/processing (a deploy mid-rebuild rolls its transaction back, releasing the lock) is
 * picked up again.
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

	/** At most this many jobs run at once; the rest wait their turn. Each running job holds one
	 * database connection for its rebuild transaction and briefly takes a second for every
	 * progress write, so an unbounded number (say, every job a restart left unfinished, resumed
	 * together) could drain Hikari's pool and stall ordinary requests. */
	static final int MAX_CONCURRENT_JOBS = 2;

	/** Shown to the athlete; the real cause is logged. An exception message can carry SQL or
	 * internal ids, so it isn't passed through. */
	static final String FAILURE_MESSAGE = "The rebuild failed. Run it again from Preferences > Best efforts.";

	private final ThresholdRebuildJobRepository jobRepository;
	private final UserRepository userRepository;
	private final ActivityService activityService;
	private final AthleteRebuildLock rebuildLock;
	private final TransactionTemplate newTransaction;
	private final boolean inline;
	private final Executor executor = Executors.newFixedThreadPool(MAX_CONCURRENT_JOBS,
			Thread.ofVirtual().name("threshold-rebuild-", 0).factory());
	/** Job ids waiting, per athlete. An athlete has an entry exactly while a worker is draining
	 * their jobs, so each athlete occupies at most one worker. Guarded by itself. */
	private final Map<String, Deque<String>> pendingByAthlete = new HashMap<>();

	public ThresholdRebuildJobService(ThresholdRebuildJobRepository jobRepository, UserRepository userRepository,
			ActivityService activityService, AthleteRebuildLock rebuildLock,
			PlatformTransactionManager transactionManager,
			@Value("${cadence.threshold-rebuild-jobs.inline:false}") boolean inline) {
		this.jobRepository = jobRepository;
		this.userRepository = userRepository;
		this.activityService = activityService;
		this.rebuildLock = rebuildLock;
		this.newTransaction = new TransactionTemplate(transactionManager);
		// REQUIRES_NEW: a job dispatched inline runs from an afterCommit callback, where the
		// committed transaction's resources are still bound - a plain REQUIRED would join it and
		// its writes would never be committed.
		this.newTransaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
		this.inline = inline;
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
		executor.execute(() -> drain(athleteId));
	}

	private void drain(String athleteId) {
		while (true) {
			String jobId;
			synchronized (pendingByAthlete) {
				jobId = pendingByAthlete.get(athleteId).poll();
				if (jobId == null) {
					pendingByAthlete.remove(athleteId);
					return;
				}
			}
			execute(jobId, athleteId);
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

	/** Never throws, so one failed job doesn't stop a worker draining the athlete's next. */
	private void execute(String jobId, String athleteId) {
		long startedNanos = System.nanoTime();
		try {
			Boolean ran = newTransaction.execute(status -> {
				// Wait out any other rewrite of this athlete's ledgers - including this same job,
				// run by another instance - before looking at the job at all.
				try {
					rebuildLock.acquire(athleteId);
				}
				catch (ConflictException e) {
					// Another rebuild held the lock for the whole wait - most likely this same
					// job, still running on another instance. Leave the job alone: marking it
					// failed would contradict the run that's still going.
					log.warn("Threshold rebuild job {} gave up waiting for athlete {}'s rebuild lock", jobId, athleteId);
					return false;
				}
				ThresholdRebuildJobStatus current = jobRepository.findStatusById(jobId).orElse(null);
				if (current == null || current.isFinished()) {
					return false;
				}
				Claimed claimed = claim(jobId);
				log.info("Threshold rebuild job {} started: athlete {}, fields {}, from {}", jobId, athleteId,
						claimed.fields(), claimed.fromDate());
				User athlete = userRepository.findById(athleteId)
						.orElseThrow(() -> new NotFoundException("No such athlete."));
				activityService.recomputeAfterDuplicateChange(athlete, claimed.fields(), claimed.fromDate(),
						new ProgressWriter(jobId));
				// In the rebuild's own transaction: the job is ready exactly when the rebuild has
				// committed. A failed commit leaves it unfinished, and it is marked failed below.
				jobRepository.markFinished(jobId, ThresholdRebuildJobStatus.READY, "", Instant.now());
				return true;
			});
			if (Boolean.TRUE.equals(ran)) {
				log.info("Threshold rebuild job {} finished in {} ms", jobId, elapsedMillis(startedNanos));
			}
		}
		catch (Throwable e) {
			// Throwable, not just RuntimeException: an Error (out of memory, say) would otherwise
			// leave the job processing forever, with the frontend still polling it.
			log.error("Threshold rebuild job {} failed after {} ms", jobId, elapsedMillis(startedNanos), e);
			markFailed(jobId);
		}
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

	/** Writes progress in its own transaction, so a poller sees it while the rebuild's own
	 * (much longer) transaction is still open. */
	private final class ProgressWriter implements ActivityService.RebuildProgress {

		private final String jobId;
		private String lastPhase;
		private long lastWriteMillis;

		ProgressWriter(String jobId) {
			this.jobId = jobId;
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
			newTransaction.executeWithoutResult(tx -> jobRepository.findById(jobId).ifPresent(job -> {
				job.setPhase(phase);
				job.setProcessedItems(current);
				job.setTotalItems(total);
			}));
		}
	}
}
