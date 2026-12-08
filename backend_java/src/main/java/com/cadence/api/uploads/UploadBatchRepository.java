package com.cadence.api.uploads;

import java.time.Instant;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface UploadBatchRepository extends JpaRepository<UploadBatch, String> {

	@Modifying
	@Query("DELETE FROM UploadBatch b WHERE b.athlete.id = :athleteId AND (SELECT COUNT(u) FROM Upload u WHERE u.batch.id = b.id) = 0")
	int deleteOrphanedByAthleteId(@Param("athleteId") String athleteId);

	/** Issue #656: the finalizer's claim on a batch, so only one of several racing
	 * {@code maybeFinalize} calls completes it. Postgres makes a concurrent caller's UPDATE wait
	 * on the row lock and then match no row (the WHERE re-runs against the locked row's latest
	 * committed version), so a 0 return means "already completed, or another call is mid-claim
	 * right now" and the loser must not queue a rebuild or fire upload_batch.completed. The
	 * status is a bound parameter, not a JPQL enum literal, so it binds through the entity's own
	 * enum mapping.
	 *
	 * <p>{@code clearAutomatically} keeps the persistence context from holding a stale batch
	 * copy: without it a batch loaded before the claim (e.g. a caller that fetches the batch,
	 * finalizes, then saves the batch in one transaction) could flush the pre-claim status over
	 * the completed row. {@code flushAutomatically} orders any such pending flush before the
	 * claim instead of after it. */
	@Modifying(clearAutomatically = true, flushAutomatically = true)
	@Query("UPDATE UploadBatch b SET b.status = :completed, b.completedAt = :now "
			+ "WHERE b.id = :id AND b.status <> :completed")
	int markCompletedIfNotAlready(@Param("id") String batchId, @Param("completed") UploadBatchStatus completed,
			@Param("now") Instant now);
}
