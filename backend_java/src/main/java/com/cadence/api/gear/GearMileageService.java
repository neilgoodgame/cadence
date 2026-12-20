package com.cadence.api.gear;

import java.time.LocalDate;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.springframework.stereotype.Service;

/**
 * Keeps Bike.distanceKm/hours/rides, Shoe.km and Component.km/hours/rides in sync with the
 * activities currently linked to them.
 *
 * These fields are also directly, manually editable (the /gear screen, CSV import, data
 * export/import) - this only ever applies a delta on top of whatever's there, it never treats
 * the field as purely computed.
 *
 * Issue #689: bikes now also track hours and rides, on exactly the same change paths as
 * distance (bike link set/cleared/swapped, duplicate mark/unmark, delete). Hours use the
 * activity's moving time, falling back to elapsed seconds when the file carried none (see
 * Activity.gearTimeSeconds), rounded to centi-hours per activity - the same "sum of
 * individually-rounded deltas" discipline that keeps the km backout in deleteAllActivities
 * exact. Every bike-linked activity counts as one ride regardless of distance: a zero-km
 * trainer or Zwift ride is still a ride.
 *
 * <p>The invariant (PR #707 review, findings 1-4): gear totals track VISIBLE linked
 * activities. A duplicate-marked activity contributes nothing - marking retracts its
 * contribution and un-marking restores it onto whatever is linked then - so no other path
 * (delete, delete-all, gear edits while marked) may retract or re-add it, and paths that
 * link activities without going through updateActivity (merge field copies, data import)
 * must add the contribution up front, or a later backout goes negative.
 *
 * <p>Issue #690: components join the same paths. A ride contributes to every component with an
 * installation on the activity's bike whose window covers the activity date (installedOn <=
 * date < removedOn), so a part's totals follow it across bikes and a ride only counts for the
 * bike (and the parts fitted there) it was actually on that day. Component totals take the
 * same per-activity rounded km/hours and the same 1-ride-per-activity rule as bikes.
 */
@Service
public class GearMileageService {

	/** One activity as far as gear aggregation is concerned: which bike it was linked to, the
	 * date its ride contributions key on, and its distance/gear-time. Built by the callers
	 * (ActivityService's delete-all, ImportReader) from per-activity query rows, so this
	 * service stays independent of the activities package - see the class docs above. */
	public record RideRow(String bikeId, LocalDate date, double distanceKm, int timeSeconds) {
	}

	/** Turns one (bikeId, start_date, distance, gear-time) native-query row into a RideRow;
	 * accepts every shape Hibernate can hand back for a {@code ::date} projection (LocalDate,
	 * java.sql.Date or LocalDateTime), so ActivityService's delete-all and ImportReader share
	 * one row-reading path for the bike and component backouts/adds. */
	public static RideRow rowFrom(Object bikeId, Object date, Object km, Object seconds) {
		LocalDate day;
		if (date instanceof LocalDate ld) {
			day = ld;
		}
		else if (date instanceof java.sql.Date sd) {
			day = sd.toLocalDate();
		}
		else if (date instanceof java.time.LocalDateTime ldt) {
			day = ldt.toLocalDate();
		}
		else {
			throw new IllegalStateException(
					"Unexpected date projection type: " + (date == null ? "null" : date.getClass()));
		}
		return new RideRow((String) bikeId, day, ((Number) km).doubleValue(), ((Number) seconds).intValue());
	}

	/** The batch form of {@link #rowFrom} for a (bikeId, date, km, seconds) query result. */
	public static List<RideRow> rowStream(List<Object[]> rows) {
		return rows.stream().map(row -> rowFrom(row[0], row[1], row[2], row[3])).toList();
	}

	private final BikeRepository bikeRepository;
	private final ShoeRepository shoeRepository;
	private final ComponentRepository componentRepository;
	private final ComponentInstallationRepository installationRepository;

	public GearMileageService(BikeRepository bikeRepository, ShoeRepository shoeRepository,
			ComponentRepository componentRepository, ComponentInstallationRepository installationRepository) {
		this.bikeRepository = bikeRepository;
		this.shoeRepository = shoeRepository;
		this.componentRepository = componentRepository;
		this.installationRepository = installationRepository;
	}

	/** The hours delta of a single activity's time (#689). Public because
	 * deleteAllActivities must build its aggregated backout from the same per-activity
	 * rounded values rather than rounding one aggregate - the invariant that keeps the
	 * backout cancel the incremental deltas exactly. */
	public static double roundGearHours(int timeSeconds) {
		return Math.round(timeSeconds / 36.0) / 100.0;
	}

	private void applyBikeDelta(String bikeId, int deltaKm, double deltaHours, int deltaRides) {
		if (bikeId == null || (deltaKm == 0 && deltaHours == 0.0 && deltaRides == 0)) {
			return;
		}
		Bike bike = bikeRepository.findById(bikeId).orElseThrow();
		bike.setDistanceKm(bike.getDistanceKm() + deltaKm);
		// Re-round after accumulating so the stored value stays at centi-hour granularity and
		// unlinking an activity cancels its original delta down to the last decimal.
		bike.setHours(Math.round((bike.getHours() + deltaHours) * 100.0) / 100.0);
		bike.setRides(bike.getRides() + deltaRides);
		bikeRepository.save(bike);
	}

	private void applyShoeDelta(String shoeId, int delta) {
		if (shoeId == null || delta == 0) {
			return;
		}
		Shoe shoe = shoeRepository.findById(shoeId).orElseThrow();
		shoe.setKm(shoe.getKm() + delta);
		shoeRepository.save(shoe);
	}

	/** Applies one component's accumulated delta, centi-hour re-rounded like the bike delta. */
	private void applyComponentDelta(String componentId, int deltaKm, double deltaHours, int deltaRides) {
		if (deltaKm == 0 && deltaHours == 0.0 && deltaRides == 0) {
			return;
		}
		Component component = componentRepository.findById(componentId).orElseThrow();
		component.setKm(component.getKm() + deltaKm);
		component.setHours(Math.round((component.getHours() + deltaHours) * 100.0) / 100.0);
		component.setRides(component.getRides() + deltaRides);
		componentRepository.save(component);
	}

	/** #690: the single-activity component hook, used on the live change paths (link
	 * set/clear/swap, duplicate mark/unmark). sign is +1 (contribute) or -1 (retract). Windows
	 * never overlap per component, so a covered component is looked up at most once per side. */
	private void applyComponentsForRide(String bikeId, LocalDate date, int sign, double distanceKm, int timeSeconds) {
		if (bikeId == null || date == null || (distanceKm == 0.0 && timeSeconds == 0)) {
			return;
		}
		int deltaKm = sign * Math.round((float) distanceKm);
		double deltaHours = sign * roundGearHours(timeSeconds);
		int deltaRides = sign;
		for (ComponentInstallation installation : installationRepository.findCovering(bikeId, date)) {
			applyComponentDelta(installation.getComponent().getId(), deltaKm, deltaHours, deltaRides);
		}
	}

	/** #690: the aggregated form of {@link #applyComponentsForRide}, for delete-all's backout
	 * and the import's up-front add. Rows are grouped per component first (a component's
	 * windows don't overlap, so each row matches at most one of its windows) and each
	 * component gets exactly one delta, built from per-activity rounded values - the same
	 * discipline the bike aggregation next to it in deleteAllActivities uses. */
	private void applyComponentRows(List<RideRow> rows, int sign) {
		Map<String, double[]> totalsByComponent = new HashMap<>();
		Map<String, List<ComponentInstallation>> windowsByBike = new HashMap<>();
		for (RideRow row : rows) {
			if (row.bikeId() == null || row.date() == null) {
				continue;
			}
			List<ComponentInstallation> windows = windowsByBike.computeIfAbsent(
					row.bikeId(), installationRepository::findAllCoveredByBike);
			for (ComponentInstallation installation : windows) {
				if (installation.getInstalledOn().isAfter(row.date())
						|| (installation.getRemovedOn() != null && !row.date().isBefore(installation.getRemovedOn()))) {
					continue;
				}
				double[] totals = totalsByComponent.computeIfAbsent(
						installation.getComponent().getId(), k -> new double[3]);
				totals[0] += Math.round((float) row.distanceKm());
				// Rolling re-round, mirroring deleteAllActivities' bike accumulator exactly so
				// the aggregate and the incremental per-activity deltas cancel to zero.
				totals[1] = Math.round((totals[1] + roundGearHours(row.timeSeconds())) * 100.0) / 100.0;
				totals[2] += 1;
			}
		}
		totalsByComponent.forEach((componentId, totals) ->
				applyComponentDelta(componentId,
						sign * (int) totals[0], sign * Math.round(totals[1] * 100.0) / 100.0, sign * (int) totals[2]));
	}

	/** Call whenever an activity's bike link changes (set, cleared, or swapped) - moves the
	 * activity's distance, hours and one ride off the old bike and onto the new one, and off/
	 * onto the components fitted there at that date (#690; a component on neither side, or a
	 * date outside its window, is untouched). A no-op if the id didn't change. timeSeconds is
	 * the activity's gear time (moving time, or elapsed seconds when it has none), not yet
	 * rounded. date is the activity's date (UTC), the key for the installation windows. */
	public void applyBikeChange(String oldBikeId, String newBikeId, double distanceKm, int timeSeconds, LocalDate date) {
		if (Objects.equals(oldBikeId, newBikeId)) {
			return;
		}
		int delta = Math.round((float) distanceKm);
		double hours = roundGearHours(timeSeconds);
		applyBikeDelta(oldBikeId, -delta, -hours, -1);
		applyBikeDelta(newBikeId, delta, hours, 1);
		applyComponentsForRide(oldBikeId, date, -1, distanceKm, timeSeconds);
		applyComponentsForRide(newBikeId, date, 1, distanceKm, timeSeconds);
	}

	/** deleteAllActivities' backout (#689): unlike applyBikeChange, the totals are aggregated
	 * over many activities, so the caller has already summed per-activity rounded values -
	 * hours especially, where re-rounding the aggregate would not match the sum of the deltas
	 * applied one activity at a time. totalRides counts every activity on the bike. */
	public void removeBikeTotals(String bikeId, double totalDistanceKm, double totalHours, int totalRides) {
		applyBikeDelta(bikeId, -Math.round((float) totalDistanceKm), -totalHours, -totalRides);
	}

	/** #690: delete-all's component backout. Takes the same per-activity rows (bike, date,
	 * distance, gear time) the caller built the bike backout from; retracting every row from
	 * the components covering its (bike, date) keeps component counters cancel-exact with the
	 * incremental adds and the create/import backfills. */
	public void removeComponentTotals(List<RideRow> rows) {
		applyComponentRows(rows, -1);
	}

	/** Data import's counterpart (PR #707 review, finding 3): imported activities get their
	 * bike link set at row creation, bypassing the per-link deltas, so the import adds the
	 * same aggregated hours/rides afterwards - otherwise a freshly imported bike sits at
	 * 0 h / 0 rides while its activities count, and the first later delete or delete-all
	 * drives the counters negative. Distance is deliberately not part of this: a bike's
	 * distance_km arrives from the export already lifetime-summed, unlike hours/rides. */
	public void addBikeTotals(String bikeId, double totalHours, int totalRides) {
		applyBikeDelta(bikeId, 0, totalHours, totalRides);
	}

	/** #690: the import/create backfill's component counterpart - a set of components (freshly
	 * created, with their windows already saved) gets each row it was fitted for added once,
	 * in one delta per component. Used by the import (fitted components + their imported and
	 * pre-existing rides) and by create-with-past-installedOn, where the caller restricts the
	 * rows to the component's own window. */
	public void addComponentTotals(List<Component> components, List<RideRow> rows) {
		if (rows.isEmpty()) {
			return;
		}
		for (Component component : components) {
			List<ComponentInstallation> windows =
					installationRepository.findByComponentIdOrderByInstalledOnAsc(component.getId());
			List<RideRow> matching = rows.stream()
					.filter(row -> windows.stream().anyMatch(i -> windowCovers(i, row.bikeId(), row.date())))
					.toList();
			if (!matching.isEmpty()) {
				applyComponentRides(component, matching);
			}
		}
	}

	private static boolean windowCovers(ComponentInstallation installation, String bikeId, LocalDate date) {
		if (bikeId == null || date == null || !installation.getBike().getId().equals(bikeId)) {
			return false;
		}
		return !installation.getInstalledOn().isAfter(date)
				&& (installation.getRemovedOn() == null || date.isBefore(installation.getRemovedOn()));
	}

	/** One component's aggregated add over already window-matched rows - a single re-rounded
	 * delta, built from per-activity rounded values (see the invariant in the class docs).
	 * Public for ImportReader, which builds rows per component from its imported data. */
	public void applyComponentRides(Component component, List<RideRow> rows) {
		applyComponentRides(component, rows, 1);
	}

	/** {@code sign} is +1 to contribute or -1 to retract (window-shift re-syncs use both). */
	public void applyComponentRides(Component component, List<RideRow> rows, int sign) {
		double km = 0.0;
		double hours = 0.0;
		int rides = 0;
		for (RideRow row : rows) {
			km += Math.round((float) row.distanceKm());
			hours = Math.round((hours + roundGearHours(row.timeSeconds())) * 100.0) / 100.0;
			rides += 1;
		}
		applyComponentDelta(component.getId(), sign * (int) km, sign * Math.round(hours * 100.0) / 100.0,
				sign * rides);
	}

	/** Same as applyBikeChange, for a shoe link. Shoes have no hours/rides fields, so #689
	 * leaves this distance-only. */
	public void applyShoeChange(String oldShoeId, String newShoeId, double distanceKm) {
		if (Objects.equals(oldShoeId, newShoeId)) {
			return;
		}
		int delta = Math.round((float) distanceKm);
		applyShoeDelta(oldShoeId, -delta);
		applyShoeDelta(newShoeId, delta);
	}

	/** Issue #498: a duplicate-marked activity's distance must not double-count on its bike/
	 * shoe's mileage total alongside its primary's. Mirrors clearing the bike/shoe link for
	 * mileage purposes when an activity becomes a duplicate, and restoring it when it stops
	 * being one - but the link itself is left untouched, so un-marking restores the exact same
	 * bike/shoe without the caller re-specifying it. A no-op if duplicate status didn't
	 * actually change (e.g. unmarkDuplicate called on an activity that wasn't a duplicate).
	 * Issue #689: the taken-away/restored amounts now include hours and the ride count, same
	 * paths as distance. Issue #690: same for the components fitted on the bike at the
	 * activity's date - a duplicate contributes to no component either, and un-marking
	 * restores onto whatever window still covers the date. Takes the raw bike/shoe ids,
	 * distance, time and date rather than an Activity, matching applyBikeChange/
	 * applyShoeChange above - keeps this service from depending on the activities package. */
	public void applyDuplicateChange(String bikeId, String shoeId, double distanceKm, int timeSeconds,
			LocalDate date, boolean wasDuplicate, boolean isDuplicate) {
		if (wasDuplicate == isDuplicate) {
			return;
		}
		if (isDuplicate) {
			applyBikeChange(bikeId, null, distanceKm, timeSeconds, date);
			applyShoeChange(shoeId, null, distanceKm);
		}
		else {
			applyBikeChange(null, bikeId, distanceKm, timeSeconds, date);
			applyShoeChange(null, shoeId, distanceKm);
		}
	}
}
