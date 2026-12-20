package com.cadence.api.gear;

import java.time.LocalDate;
import java.util.List;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface ComponentInstallationRepository extends JpaRepository<ComponentInstallation, Long> {

	/**
	 * The installations covering {@code date} on {@code bikeId}, components eager-fetched with
	 * them - GearMileageService's ride-change lookup, one query per changed activity instead of
	 * per changed activity times component. Eager because the mileage service applies the
	 * component deltas immediately after, outside any session that could walk the chain.
	 */
	@Query("select i from ComponentInstallation i join fetch i.component where i.bike.id = :bikeId "
			+ "and i.installedOn <= :date and (i.removedOn is null or :date < i.removedOn)")
	List<ComponentInstallation> findCovering(@Param("bikeId") String bikeId, @Param("date") LocalDate date);

	/** All windows of one component, oldest first - response shape and window re-syncs. */
	List<ComponentInstallation> findByComponentIdOrderByInstalledOnAsc(String componentId);

	/** All windows on a bike, components eager-fetched - the delete-all/import aggregation
	 * loads this once per bike and matches windows against activity rows in memory. */
	@Query("select i from ComponentInstallation i join fetch i.component where i.bike.id = :bikeId")
	List<ComponentInstallation> findAllCoveredByBike(@Param("bikeId") String bikeId);

	/** The single open window (removedOn null) of a component, if any. */
	java.util.Optional<ComponentInstallation> findFirstByComponentIdAndRemovedOnIsNull(String componentId);

	List<ComponentInstallation> findByBikeIdAndRemovedOnIsNull(String bikeId);

	long countByBikeIdAndRemovedOnIsNull(String bikeId);

	/** One-per-type enforcement (issue #690): windows of same-type components on the bike that
	 * overlap [from, to), the fitted component itself excluded. {@code to} is GearService's
	 * FAR_FUTURE sentinel (9999-12-31, not LocalDate.MAX - that one overflows the Postgres
	 * date range) for an open window. */
	@Query("select i from ComponentInstallation i join fetch i.component c where i.bike.id = :bikeId "
			+ "and c.type = :type and c.id <> :excludeComponentId and i.installedOn < :to "
			+ "and (i.removedOn is null or i.removedOn > :from)")
	List<ComponentInstallation> findTypeConflicts(@Param("bikeId") String bikeId, @Param("type") String type,
			@Param("from") java.time.LocalDate from, @Param("to") java.time.LocalDate to,
			@Param("excludeComponentId") String excludeComponentId);
}
