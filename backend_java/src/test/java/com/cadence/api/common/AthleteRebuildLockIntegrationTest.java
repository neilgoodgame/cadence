package com.cadence.api.common;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import javax.sql.DataSource;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;

/** Issue #648: AthleteRebuildLock keeps two athlete-wide rebuilds of one athlete from
 * overlapping. The "other rebuild" here is a session-level advisory lock on the same key, held on
 * a connection of the test's own - the same key a running ThresholdRebuildJob
 * holds. */
class AthleteRebuildLockIntegrationTest extends IntegrationTest {

	@Autowired
	private DataSource dataSource;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private TssRecomputeService tssRecomputeService;

	@AfterEach
	void clearRequest() {
		RequestContextHolder.resetRequestAttributes();
	}

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Rebuild Lock Test");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Connection holdLock(String athleteId) throws Exception {
		Connection connection = dataSource.getConnection();
		try (PreparedStatement statement = connection.prepareStatement("select pg_advisory_lock(hashtextextended(?, 0))")) {
			statement.setString(1, "threshold-rebuild:" + athleteId);
			statement.execute();
		}
		return connection;
	}

	private void release(Connection connection, String athleteId) throws Exception {
		try (PreparedStatement statement = connection.prepareStatement("select pg_advisory_unlock(hashtextextended(?, 0))")) {
			statement.setString(1, "threshold-rebuild:" + athleteId);
			statement.execute();
		}
		connection.close();
	}

	/** Issue #648 review: a failed unlock mustn't leave the lock on a pooled connection, whose
	 * close() keeps the session (and the lock) open. Here the unlock fails because the
	 * connection's transaction is aborted; the connection is evicted and the lock goes with it. */
	@Test
	void aFailedUnlockDiscardsTheConnectionSoTheLockDoesNotLeak() throws Exception {
		User athlete = newAthlete("rebuild-lock-failed-unlock@example.cc");
		Connection connection = holdLock(athlete.getId());
		connection.setAutoCommit(false);
		try (PreparedStatement statement = connection.prepareStatement("select 1 / 0")) {
			assertThatThrownBy(statement::execute).isInstanceOf(java.sql.SQLException.class);
		}

		rebuildLock.release(connection, athlete.getId());

		rebuildLock.waitUntilFree(athlete.getId());
	}

	@Test
	void aRequestGivesUpWithAConflictWhileAnotherRebuildHoldsTheLock() throws Exception {
		User athlete = newAthlete("rebuild-lock-request@example.cc");
		RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(new MockHttpServletRequest()));
		Connection held = holdLock(athlete.getId());
		try {
			long started = System.nanoTime();
			assertThatThrownBy(() -> tssRecomputeService.recomputeForAthlete(athlete))
					.isInstanceOf(ConflictException.class)
					.hasMessage(AthleteRebuildLock.BUSY_MESSAGE);
			assertThat(System.nanoTime() - started).isGreaterThanOrEqualTo(AthleteRebuildLock.REQUEST_WAIT.toNanos());
		}
		finally {
			release(held, athlete.getId());
		}
		// Free again once the other rebuild is done.
		assertThat(tssRecomputeService.recomputeForAthlete(athlete)).isZero();
	}

	@Test
	void backgroundWorkWaitsForTheOtherRebuildToFinish() throws Exception {
		User athlete = newAthlete("rebuild-lock-background@example.cc");
		Connection held = holdLock(athlete.getId());
		CompletableFuture<Integer> rebuild;
		try {
			// No request bound to this thread, so it waits rather than failing.
			rebuild = CompletableFuture.supplyAsync(() -> tssRecomputeService.recomputeForAthlete(athlete));
			Thread.sleep(1000);
			assertThat(rebuild).isNotDone();
		}
		finally {
			release(held, athlete.getId());
		}
		assertThat(rebuild.get(10, TimeUnit.SECONDS)).isZero();
	}

	@Autowired
	private AthleteRebuildLock rebuildLock;
	@Autowired
	private com.cadence.api.athletes.ThresholdHistoryService thresholdHistoryService;

	/** Issue #648: the background job holds the lock across its ledger transaction and TSS batches.
	 * On its own thread the lock is then already held; on any other it is busy. */
	@Test
	void aThreadHoldIsReEnteredOnThatThreadAndBusyEverywhereElse() throws Exception {
		User athlete = newAthlete("rebuild-lock-hold@example.cc");
		try (AthleteRebuildLock.Hold hold = rebuildLock.holdForThread(athlete.getId())) {
			assertThat(tssRecomputeService.recomputeForAthlete(athlete)).isZero();
			CompletableFuture<Throwable> elsewhere = CompletableFuture.supplyAsync(() -> {
				RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(new MockHttpServletRequest()));
				try {
					tssRecomputeService.recomputeForAthlete(athlete);
					return null;
				}
				catch (Throwable e) {
					return e;
				}
				finally {
					RequestContextHolder.resetRequestAttributes();
				}
			});
			assertThat(elsewhere.get(30, TimeUnit.SECONDS)).isInstanceOf(ConflictException.class);
		}
		RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(new MockHttpServletRequest()));
		assertThat(tssRecomputeService.recomputeForAthlete(athlete)).isZero();
	}

	@Test
	void waitUntilFreeIsAConflictWhileAnotherRebuildHoldsTheLock() throws Exception {
		User athlete = newAthlete("rebuild-lock-wait-until-free@example.cc");
		Connection held = holdLock(athlete.getId());
		try {
			assertThatThrownBy(() -> rebuildLock.waitUntilFree(athlete.getId()))
					.isInstanceOf(ConflictException.class);
		}
		finally {
			release(held, athlete.getId());
		}
		rebuildLock.waitUntilFree(athlete.getId());
	}

	/** Issue #648 review: a threshold refresh writes the ledger, so it waits for a running rebuild. */
	@Test
	void aThresholdRefreshIsALedgerWriterAndWaitsForTheLock() throws Exception {
		User athlete = newAthlete("rebuild-lock-refresh@example.cc");
		RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(new MockHttpServletRequest()));
		Connection held = holdLock(athlete.getId());
		try {
			assertThatThrownBy(() -> thresholdHistoryService.refreshField(athlete,
					com.cadence.api.athletes.ThresholdField.FTP)).isInstanceOf(ConflictException.class);
		}
		finally {
			release(held, athlete.getId());
		}
	}

	@Test
	void differentAthletesDoNotWaitForEachOther() throws Exception {
		User busy = newAthlete("rebuild-lock-busy@example.cc");
		User other = newAthlete("rebuild-lock-other@example.cc");
		RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(new MockHttpServletRequest()));
		Connection held = holdLock(busy.getId());
		try {
			assertThat(tssRecomputeService.recomputeForAthlete(other)).isZero();
		}
		finally {
			release(held, busy.getId());
		}
	}
}
