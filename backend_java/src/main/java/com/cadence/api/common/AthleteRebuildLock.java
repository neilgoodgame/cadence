package com.cadence.api.common;

import com.cadence.api.common.error.ConflictException;
import jakarta.persistence.EntityManager;
import jakarta.persistence.PersistenceContext;
import java.time.Duration;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.web.context.request.RequestContextHolder;

/**
 * Serializes every athlete-wide rewrite of one athlete's threshold ledgers and TSS ratings
 * (ThresholdHistoryService.rebuildHistory/rebuildHistoryFrom, TssRecomputeService's athlete-wide
 * re-rates): the background ThresholdRebuildJob a merge queues, Preferences' manual rebuilds, and
 * the cascades unmerge, duplicate changes, source swaps, threshold exclusions and uploads run
 * inline. Two of these overlapping would race on the ledger's delete-then-rewrite (one loses with
 * a StaleStateException, or the ledger ends up a mix of both) - and since a merge's rebuild moved
 * into a minutes-long background job (issue #648), overlaps are no longer rare.
 *
 * <p>A Postgres transaction-scoped advisory lock, so it is held until the transaction that took
 * it commits or rolls back - releasing it any earlier would let the next rebuild read the ledger
 * before this one's rewrite is visible. Re-taking it in the same transaction is a no-op, so the
 * nested calls inside one cascade don't block themselves.
 *
 * <p>An HTTP request waits {@link #REQUEST_WAIT} for it, then fails with a 409 - waiting out a
 * minutes-long rebuild would just hit CloudFront's 120s timeout again, and the request may hold
 * row locks the rebuild needs. Background work (the job itself, upload batches, SSE recomputes)
 * waits up to {@link #BACKGROUND_WAIT}. Mirrors backend's athletes/rebuild_lock.py.
 */
@Component
public class AthleteRebuildLock {

	static final Duration REQUEST_WAIT = Duration.ofSeconds(5);
	static final Duration BACKGROUND_WAIT = Duration.ofMinutes(30);
	private static final long POLL_MILLIS = 250;

	public static final String BUSY_MESSAGE =
			"A threshold and TSS rebuild is running for this athlete. Try again once it finishes.";

	@PersistenceContext
	private EntityManager entityManager;

	/** Takes the athlete's rebuild lock for the rest of the current transaction, waiting as
	 * described on the class. Throws {@link ConflictException} if it is still held by another
	 * transaction when the wait runs out. */
	public void acquire(String athleteId) {
		if (!TransactionSynchronizationManager.isActualTransactionActive()) {
			throw new IllegalStateException("AthleteRebuildLock.acquire needs an active transaction.");
		}
		Duration wait = RequestContextHolder.getRequestAttributes() != null ? REQUEST_WAIT : BACKGROUND_WAIT;
		long deadline = System.nanoTime() + wait.toNanos();
		while (!tryAcquire(athleteId)) {
			if (System.nanoTime() >= deadline) {
				throw new ConflictException(BUSY_MESSAGE);
			}
			try {
				Thread.sleep(POLL_MILLIS);
			}
			catch (InterruptedException e) {
				Thread.currentThread().interrupt();
				throw new ConflictException(BUSY_MESSAGE);
			}
		}
	}

	private boolean tryAcquire(String athleteId) {
		Object acquired = entityManager.createNativeQuery("select pg_try_advisory_xact_lock(hashtext(:key))")
				.setParameter("key", "threshold-rebuild:" + athleteId).getSingleResult();
		return Boolean.TRUE.equals(acquired);
	}
}
