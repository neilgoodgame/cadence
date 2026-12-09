package com.cadence.api.athletes;

import java.time.Instant;
import java.util.Collection;
import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface ThresholdRebuildJobRepository extends JpaRepository<ThresholdRebuildJob, String> {

	Optional<ThresholdRebuildJob> findByIdAndAthleteId(String id, String athleteId);

	List<ThresholdRebuildJob> findByStatusInOrderByCreatedAt(Collection<ThresholdRebuildJobStatus> statuses);

	/** The job's status straight from the database, without loading the entity into the caller's
	 * persistence context - the rebuild's long transaction reads it this way, so it never holds a
	 * stale copy of the progress columns that are written meanwhile in their own transactions. */
	@Query("select j.status from ThresholdRebuildJob j where j.id = :id")
	Optional<ThresholdRebuildJobStatus> findStatusById(@Param("id") String id);

	/** Sets just the finishing columns, leaving the progress columns as the last progress write
	 * left them. */
	@Modifying(flushAutomatically = true, clearAutomatically = true)
	@Query("update ThresholdRebuildJob j set j.status = :status, j.errorMessage = :errorMessage, "
			+ "j.completedAt = :completedAt where j.id = :id")
	int markFinished(@Param("id") String id, @Param("status") ThresholdRebuildJobStatus status,
			@Param("errorMessage") String errorMessage, @Param("completedAt") Instant completedAt);
}
