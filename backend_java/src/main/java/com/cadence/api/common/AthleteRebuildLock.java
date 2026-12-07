package com.cadence.api.common;

import com.cadence.api.common.error.ConflictException;
import com.zaxxer.hikari.HikariDataSource;
import jakarta.persistence.EntityManager;
import jakarta.persistence.PersistenceContext;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.Duration;
import java.util.HashSet;
import java.util.Set;
import javax.sql.DataSource;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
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
 *
 * <p>{@link #holdForThread} is the other form, for work that spans several transactions - the
 * background ThresholdRebuildJob commits the ledger, then re-rates TSS in short batches, so it
 * doesn't keep row locks for minutes (issue #648). It takes the same key as a session-level lock
 * on a dedicated connection, held until the returned {@link Hold} is closed; {@link #acquire} on
 * that thread is then a no-op for that athlete.
 */
@Component
public class AthleteRebuildLock {

	public static final Duration REQUEST_WAIT = Duration.ofSeconds(5);
	static final Duration BACKGROUND_WAIT = Duration.ofMinutes(30);
	private static final long POLL_MILLIS = 250;

	public static final String BUSY_MESSAGE =
			"A threshold and TSS rebuild is running for this athlete. Try again once it finishes.";

	private static final Logger log = LoggerFactory.getLogger(AthleteRebuildLock.class);

	/** Athletes whose lock the current thread holds through {@link #holdForThread}. */
	private static final ThreadLocal<Set<String>> HELD_BY_THREAD = ThreadLocal.withInitial(HashSet::new);

	@PersistenceContext
	private EntityManager entityManager;

	@Autowired
	private DataSource dataSource;

	/** An athlete's lock held by {@link #holdForThread} until closed. */
	public interface Hold extends AutoCloseable {

		/** Runs one statement on the lock's own connection, committed straight away, and returns
		 * its update count. A holder that needs small writes visible outside its transactions
		 * (ThresholdRebuildJobService's progress) uses this rather than taking another pooled
		 * connection on top of this one and its transaction's. */
		int update(String sql, Object... params);

		@Override
		void close();
	}

	/** Takes the athlete's rebuild lock for the rest of the current transaction, waiting as
	 * described on the class. Throws {@link ConflictException} if it is still held by another
	 * transaction when the wait runs out. */
	public void acquire(String athleteId) {
		if (!TransactionSynchronizationManager.isActualTransactionActive()) {
			throw new IllegalStateException("AthleteRebuildLock.acquire needs an active transaction.");
		}
		if (HELD_BY_THREAD.get().contains(athleteId)) {
			return;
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

	/** Takes the athlete's lock as a session-level lock on a connection of its own, waiting up to
	 * {@link #BACKGROUND_WAIT} (it is only for background work), and holds it - across any number
	 * of transactions on this thread - until the returned {@link Hold} is closed. Throws {@link
	 * ConflictException} if it is still held elsewhere when the wait runs out. */
	public Hold holdForThread(String athleteId) {
		return holdForThread(athleteId, BACKGROUND_WAIT);
	}

	/** As {@link #holdForThread(String)}, waiting {@code wait} instead. */
	public Hold holdForThread(String athleteId, Duration wait) {
		Connection connection;
		try {
			connection = dataSource.getConnection();
		}
		catch (SQLException e) {
			throw new IllegalStateException("No connection for the rebuild lock.", e);
		}
		try {
			long deadline = System.nanoTime() + wait.toNanos();
			while (!trySessionLock(connection, athleteId)) {
				if (System.nanoTime() >= deadline) {
					throw new ConflictException(BUSY_MESSAGE);
				}
				Thread.sleep(POLL_MILLIS);
			}
		}
		catch (InterruptedException e) {
			Thread.currentThread().interrupt();
			closeQuietly(connection);
			throw new ConflictException(BUSY_MESSAGE);
		}
		catch (RuntimeException | SQLException e) {
			closeQuietly(connection);
			if (e instanceof RuntimeException runtime) {
				throw runtime;
			}
			throw new IllegalStateException("Could not take the rebuild lock.", e);
		}
		HELD_BY_THREAD.get().add(athleteId);
		return new Hold() {
			@Override
			public int update(String sql, Object... params) {
				try (PreparedStatement statement = connection.prepareStatement(sql)) {
					for (int i = 0; i < params.length; i++) {
						statement.setObject(i + 1, params[i]);
					}
					int count = statement.executeUpdate();
					if (!connection.getAutoCommit()) {
						connection.commit();
					}
					return count;
				}
				catch (SQLException e) {
					throw new IllegalStateException("Could not run a statement on the rebuild lock's connection.", e);
				}
			}

			@Override
			public void close() {
				HELD_BY_THREAD.get().remove(athleteId);
				release(connection, athleteId);
			}
		};
	}

	/** Waits, as a request does ({@link #REQUEST_WAIT}), until no other rebuild holds the
	 * athlete's lock, without keeping it: takes it and lets go at once. For a streamed response to
	 * fail with a 409 before it starts rather than mid-stream. Throws {@link ConflictException}. */
	public void waitUntilFree(String athleteId) {
		Connection connection;
		try {
			connection = dataSource.getConnection();
		}
		catch (SQLException e) {
			throw new IllegalStateException("No connection for the rebuild lock.", e);
		}
		boolean locked = false;
		try {
			long deadline = System.nanoTime() + REQUEST_WAIT.toNanos();
			while (!trySessionLock(connection, athleteId)) {
				if (System.nanoTime() >= deadline) {
					throw new ConflictException(BUSY_MESSAGE);
				}
				Thread.sleep(POLL_MILLIS);
			}
			locked = true;
		}
		catch (InterruptedException e) {
			Thread.currentThread().interrupt();
			throw new ConflictException(BUSY_MESSAGE);
		}
		catch (SQLException e) {
			throw new IllegalStateException("Could not check the rebuild lock.", e);
		}
		finally {
			if (locked) {
				release(connection, athleteId);
			}
			else {
				closeQuietly(connection);
			}
		}
	}

	/** Releases a session lock taken on {@code connection} and hands the connection back. If the
	 * unlock fails, the connection is evicted from the pool instead of returned to it: a pooled
	 * connection's close() keeps its Postgres session open, so the athlete's lock would stay held
	 * - every rebuild of theirs blocked - until Hikari happened to retire it. Evicting closes the
	 * physical connection, and ending the session releases the lock. */
	void release(Connection connection, String athleteId) {
		try (PreparedStatement statement = connection.prepareStatement("select pg_advisory_unlock(hashtextextended(?, 0))")) {
			statement.setString(1, key(athleteId));
			statement.execute();
		}
		catch (SQLException | RuntimeException e) {
			log.warn("Could not release athlete {}'s rebuild lock; discarding its connection to end the session",
					athleteId, e);
			discard(connection);
			return;
		}
		closeQuietly(connection);
	}

	private void discard(Connection connection) {
		try {
			if (dataSource.isWrapperFor(HikariDataSource.class)) {
				// Closes the physical connection now, rather than when it is next returned.
				dataSource.unwrap(HikariDataSource.class).evictConnection(connection);
			}
			else {
				connection.abort(Runnable::run);
			}
		}
		catch (SQLException | RuntimeException e) {
			log.error("Could not discard the rebuild lock's connection; the lock stays held until it closes", e);
		}
	}

	private static boolean trySessionLock(Connection connection, String athleteId) throws SQLException {
		try (PreparedStatement statement = connection.prepareStatement("select pg_try_advisory_lock(hashtextextended(?, 0))")) {
			statement.setString(1, key(athleteId));
			try (ResultSet result = statement.executeQuery()) {
				return result.next() && result.getBoolean(1);
			}
		}
	}

	private static void closeQuietly(Connection connection) {
		try {
			connection.close();
		}
		catch (SQLException e) {
			log.warn("Could not close the rebuild lock's connection", e);
		}
	}

	private static String key(String athleteId) {
		return "threshold-rebuild:" + athleteId;
	}

	private boolean tryAcquire(String athleteId) {
		Object acquired = entityManager.createNativeQuery("select pg_try_advisory_xact_lock(hashtextextended(:key, 0))")
				.setParameter("key", "threshold-rebuild:" + athleteId).getSingleResult();
		return Boolean.TRUE.equals(acquired);
	}
}
