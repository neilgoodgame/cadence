package com.cadence.api.gear;

import java.util.Objects;
import org.springframework.stereotype.Service;

/**
 * Keeps Bike.distanceKm/hours/rides and Shoe.km in sync with the activities currently linked
 * to them.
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
 */
@Service
public class GearMileageService {

	private final BikeRepository bikeRepository;
	private final ShoeRepository shoeRepository;

	public GearMileageService(BikeRepository bikeRepository, ShoeRepository shoeRepository) {
		this.bikeRepository = bikeRepository;
		this.shoeRepository = shoeRepository;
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

	/** Call whenever an activity's bike link changes (set, cleared, or swapped) - moves the
	 * activity's distance, hours and one ride off the old bike and onto the new one. A no-op
	 * if the id didn't change. timeSeconds is the activity's gear time (moving time, or
	 * elapsed seconds when it has none), not yet rounded. */
	public void applyBikeChange(String oldBikeId, String newBikeId, double distanceKm, int timeSeconds) {
		if (Objects.equals(oldBikeId, newBikeId)) {
			return;
		}
		int delta = Math.round((float) distanceKm);
		double hours = roundGearHours(timeSeconds);
		applyBikeDelta(oldBikeId, -delta, -hours, -1);
		applyBikeDelta(newBikeId, delta, hours, 1);
	}

	/** deleteAllActivities' backout (#689): unlike applyBikeChange, the totals are aggregated
	 * over many activities, so the caller has already summed per-activity rounded values -
	 * hours especially, where re-rounding the aggregate would not match the sum of the deltas
	 * applied one activity at a time. totalRides counts every activity on the bike. */
	public void removeBikeTotals(String bikeId, double totalDistanceKm, double totalHours, int totalRides) {
		applyBikeDelta(bikeId, -Math.round((float) totalDistanceKm), -totalHours, -totalRides);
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
	 * paths as distance. Takes the raw bike/shoe ids, distance and time rather than an
	 * Activity, matching applyBikeChange/applyShoeChange above - keeps this service from
	 * depending on the activities package. */
	public void applyDuplicateChange(String bikeId, String shoeId, double distanceKm, int timeSeconds, boolean wasDuplicate, boolean isDuplicate) {
		if (wasDuplicate == isDuplicate) {
			return;
		}
		if (isDuplicate) {
			applyBikeChange(bikeId, null, distanceKm, timeSeconds);
			applyShoeChange(shoeId, null, distanceKm);
		}
		else {
			applyBikeChange(null, bikeId, distanceKm, timeSeconds);
			applyShoeChange(null, shoeId, distanceKm);
		}
	}
}
