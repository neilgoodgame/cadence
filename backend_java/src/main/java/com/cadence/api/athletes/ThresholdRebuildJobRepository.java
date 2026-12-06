package com.cadence.api.athletes;

import java.util.Collection;
import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;

public interface ThresholdRebuildJobRepository extends JpaRepository<ThresholdRebuildJob, String> {

	Optional<ThresholdRebuildJob> findByIdAndAthleteId(String id, String athleteId);

	List<ThresholdRebuildJob> findByStatusInOrderByCreatedAt(Collection<ThresholdRebuildJobStatus> statuses);
}
