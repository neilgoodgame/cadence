package com.cadence.api.gear;

import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;

public interface ComponentRepository extends JpaRepository<Component, String> {

	List<Component> findByAthleteIdOrderByIdDesc(String athleteId);

	// Export's "counts" metadata block - across every component the athlete owns, fitted or not
	// (issue #690 moved components from bike-owned to athlete-owned; the old count walked the
	// bike chain).
	long countByAthleteId(String athleteId);

	Optional<Component> findByIdAndAthleteId(String id, String athleteId);
}
