package com.cadence.api.activities;

import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdRebuildJob;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.users.User;
import java.time.LocalDate;
import java.util.EnumSet;
import java.util.Set;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/**
 * Issue #652: turns the athlete-wide threshold-ledger/TSS rebuild that follows a stream change
 * (unmerge, primary-source swap, detach, stream patch/unpatch/clean) into one queued {@link
 * ThresholdRebuildJob}, as a merge's has been since issue #648 - inline it can outlast
 * CloudFront's 120s origin timeout.
 *
 * <p>A REST endpoint or MCP tool opens a {@link Scope} around the action. While it is open, {@link
 * ActivityPostProcessingService#recomputeAfterMerge} records what it would have rebuilt (the
 * athlete, the fields, the earliest date) here instead of rebuilding; several records - unmerge
 * re-derives the target and the un-hidden source - become one job, from the earliest date. The job
 * is queued just before the action's transaction commits, so it is saved with the change; a
 * transaction that rolls back (a preview) queues nothing. Internal callers (ingest, batch undo)
 * open no scope and keep rebuilding inline. Mirrors Django's activities/deferred_rebuild.py.
 */
@Component
public class DeferredThresholdRebuild {

	/** What happened to the rebuild, for the action's response: {@code status} is {@link
	 * ActivityMergeService#REBUILD_QUEUED} (poll {@code jobId}) or {@link
	 * ActivityMergeService#REBUILD_NOT_NEEDED} (nothing was recorded - say, a preview). */
	public record Outcome(String status, String jobId) {

		static final Outcome NOT_NEEDED = new Outcome(ActivityMergeService.REBUILD_NOT_NEEDED, null);
	}

	private static final ThreadLocal<Scope> CURRENT = new ThreadLocal<>();

	private final ThresholdRebuildJobService jobService;

	public DeferredThresholdRebuild(ThresholdRebuildJobService jobService) {
		this.jobService = jobService;
	}

	/** Opens a scope on this thread; close it (try-with-resources) when the action returns. A
	 * scope opened inside another just joins it. */
	public Scope open() {
		Scope outer = CURRENT.get();
		if (outer != null) {
			return outer.joined();
		}
		Scope scope = new Scope(this);
		CURRENT.set(scope);
		return scope;
	}

	/** Records a rebuild of {@code fields} from {@code fromDate} for {@code activity}'s athlete
	 * into the open scope, and returns true - or returns false, recording nothing, when no scope
	 * is open, for the caller to rebuild inline as before. */
	boolean defer(Activity activity, Set<ThresholdField> fields, LocalDate fromDate) {
		Scope scope = CURRENT.get();
		if (scope == null) {
			return false;
		}
		scope.record(activity, fields, fromDate);
		return true;
	}

	public static final class Scope implements AutoCloseable {

		private final DeferredThresholdRebuild owner;
		private final Scope joinedTo;
		private User athlete;
		private Activity activity;
		private final Set<ThresholdField> fields = EnumSet.noneOf(ThresholdField.class);
		private LocalDate fromDate;
		private boolean synchronizationRegistered;
		private Outcome outcome;

		private Scope(DeferredThresholdRebuild owner) {
			this.owner = owner;
			this.joinedTo = null;
		}

		private Scope(Scope joinedTo) {
			this.owner = joinedTo.owner;
			this.joinedTo = joinedTo;
		}

		private Scope joined() {
			return new Scope(this);
		}

		private boolean pending() {
			return athlete != null;
		}

		private void record(Activity changed, Set<ThresholdField> changedFields, LocalDate changedFrom) {
			if (changedFields.isEmpty()) {
				return;
			}
			if (pending() && !athlete.getId().equals(changed.getAthlete().getId())) {
				// One job is one athlete's: another athlete's change (none of the actions makes one
				// today) gets a job of its own.
				flush();
			}
			if (!pending()) {
				athlete = changed.getAthlete();
				activity = changed;
			}
			fields.addAll(changedFields);
			if (fromDate == null || changedFrom.isBefore(fromDate)) {
				fromDate = changedFrom;
				activity = changed;
			}
			if (!TransactionSynchronizationManager.isSynchronizationActive()) {
				// No transaction to wait for (recomputeAfterMerge is @Transactional, so no caller
				// reaches this today): the change is already saved, so queue now.
				flush();
				return;
			}
			if (!synchronizationRegistered) {
				synchronizationRegistered = true;
				TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
					@Override
					public void beforeCommit(boolean readOnly) {
						// Inside the transaction still: the job row is saved with the change. Scope.this:
						// a bare flush() is TransactionSynchronization's own no-op default.
						Scope.this.flush();
					}

					@Override
					public void afterCompletion(int status) {
						synchronizationRegistered = false;
						if (status != STATUS_COMMITTED) {
							// Rolled back (a preview, or a failure): the change never happened.
							Scope.this.clear();
						}
					}
				});
			}
		}

		private void flush() {
			if (!pending()) {
				return;
			}
			ThresholdRebuildJob job = owner.jobService.queue(athlete, activity, fields, fromDate);
			if (job != null) {
				outcome = new Outcome(ActivityMergeService.REBUILD_QUEUED, job.getId());
			}
			clear();
		}

		private void clear() {
			athlete = null;
			activity = null;
			fields.clear();
			fromDate = null;
		}

		/** The rebuild the action queued, once its transaction has committed. */
		public Outcome outcome() {
			if (joinedTo != null) {
				return joinedTo.outcome();
			}
			return outcome != null ? outcome : Outcome.NOT_NEEDED;
		}

		/** Ends the scope. Queues nothing: a rebuild still pending here was recorded in a
		 * transaction that never committed (the action threw), so it is discarded, as Django's
		 * scope discards one on an error. */
		@Override
		public void close() {
			if (joinedTo != null) {
				return;
			}
			clear();
			CURRENT.remove();
		}
	}
}
