package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.common.domain.Sport;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.Collections;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** Issue #689: Bike.hours/rides now follow the activities linked to the bike, on exactly the
 * paths the distance delta already used - link/unlink/swap (updateActivity), duplicate
 * mark/unmark, single delete, and delete-all. Hours count moving time (falling back to
 * elapsed seconds when the file carried none) to centi-hour precision; every linked ride
 * counts, including zero-distance Zwift/trainer rides. Mirrors the Django
 * activities/tests/test_gear_hours.py set. */
class ActivityServiceGearHoursTest extends IntegrationTest {

	@Autowired
	private ActivityService activityService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private BikeRepository bikeRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, double distanceKm, int movingTime, Integer elapsedSeconds) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Hours Session");
		activity.setStartDate(Instant.parse("2026-01-01T07:00:00Z"));
		activity.setDistanceKm(distanceKm);
		activity.setMovingTime(movingTime);
		activity.setElapsedSeconds(elapsedSeconds);
		return activityRepository.save(activity);
	}

	private Bike newBike(User athlete, String name) {
		return newBike(athlete, name, 0.0, 0);
	}

	private Bike newBike(User athlete, String name, double hours, int rides) {
		Bike bike = new Bike();
		bike.setAthlete(athlete);
		bike.setName(name);
		bike.setHours(hours);
		bike.setRides(rides);
		return bikeRepository.save(bike);
	}

	private Bike reload(Bike bike) {
		return bikeRepository.findById(bike.getId()).orElseThrow();
	}

	private Activity reload(Activity activity) {
		return activityRepository.findById(activity.getId()).orElseThrow();
	}

	private void link(Activity activity, String bikeId) {
		activityService.updateActivity(activity, Collections.singletonMap("bike_id", bikeId));
	}

	@Test
	void linkingZeroDistanceZwiftRideAddsHoursAndRides() {
		// The issue's acceptance case: 1 h 30 min, 0 km.
		User athlete = newAthlete("gear-hours-zwift@example.cc");
		Bike bike = newBike(athlete, "Hours Zwift Trainer");
		Activity activity = newActivity(athlete, 0.0, 5400, 5400);

		link(reload(activity), bike.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(1.5);
		assertThat(after.getRides()).isEqualTo(1);
	}

	@Test
	void unlinkingRestoresHoursAndRides() {
		User athlete = newAthlete("gear-hours-unlink@example.cc");
		Bike bike = newBike(athlete, "Hours Unlink Bike");
		Activity activity = newActivity(athlete, 0.0, 5400, 5400);
		link(reload(activity), bike.getId());

		link(reload(activity), null);

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(0.0);
		assertThat(after.getRides()).isEqualTo(0);
	}

	@Test
	void swappingBikesMovesHoursAndRides() {
		// A pre-seeded odometer (manually maintained before #689) must survive the swap - only
		// the moving ride's own deltas travel.
		User athlete = newAthlete("gear-hours-swap@example.cc");
		Bike bikeA = newBike(athlete, "Hours Swap A", 10.0, 10);
		Bike bikeB = newBike(athlete, "Hours Swap B", 0.0, 0);
		Activity activity = newActivity(athlete, 0.0, 5400, 5400);
		link(reload(activity), bikeA.getId());

		link(reload(activity), bikeB.getId());

		Bike a = reload(bikeA);
		Bike b = reload(bikeB);
		assertThat(a.getHours()).isCloseTo(10.0, within(1e-6)); // back to its seed: +1.5 on link, -1.5 on swap away
		assertThat(a.getRides()).isEqualTo(10);
		assertThat(b.getHours()).isEqualTo(1.5);
		assertThat(b.getRides()).isEqualTo(1);
	}

	@Test
	void markingAndUnmarkingADuplicateRetractsAndRestoresHoursAndRides() {
		User athlete = newAthlete("gear-hours-duplicate@example.cc");
		Bike bike = newBike(athlete, "Hours Duplicate Bike");
		Activity primary = newActivity(athlete, 40.0, 4200, 4500);
		Activity duplicate = newActivity(athlete, 40.0, 4200, 4500);
		link(reload(primary), bike.getId());
		link(reload(duplicate), bike.getId());
		assertThat(reload(bike).getRides()).isEqualTo(2);

		activityService.markDuplicate(duplicate.getId(), primary.getId());

		// 4200 s rounds to 1.17 h per ride: 2 x 1.17 linked, one retracted.
		Bike retracted = reload(bike);
		assertThat(retracted.getHours()).isCloseTo(1.17, within(1e-6));
		assertThat(retracted.getRides()).isEqualTo(1);

		activityService.unmarkDuplicate(duplicate.getId());

		Bike restored = reload(bike);
		assertThat(restored.getHours()).isCloseTo(2.34, within(1e-6));
		assertThat(restored.getRides()).isEqualTo(2);
	}

	@Test
	void deletingAnActivityRemovesItsHoursAndRides() {
		User athlete = newAthlete("gear-hours-delete@example.cc");
		Bike bike = newBike(athlete, "Hours Delete Bike");
		Activity activity = newActivity(athlete, 0.0, 5400, 5400);
		link(reload(activity), bike.getId());
		assertThat(reload(bike).getRides()).isEqualTo(1);

		activityService.deleteActivity(activity.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(0.0);
		assertThat(after.getRides()).isEqualTo(0);
	}

	@Test
	void deleteAllCancelsEveryLinkedRidesDeltasExactly() {
		// Rounding discipline: delete-all backs out an aggregate built from the same
		// per-activity rounded values the incremental link applied, so a bike ends at exactly
		// its pre-link seed - here zero, over awkward durations where per-ride rounding
		// would otherwise drift (37 s, 4321 s).
		User athlete = newAthlete("gear-hours-delete-all@example.cc");
		Bike bike = newBike(athlete, "Hours Delete All Bike");
		link(reload(newActivity(athlete, 10.0, 1800, 1800)), bike.getId());
		link(reload(newActivity(athlete, 0.2, 37, null)), bike.getId());
		link(reload(newActivity(athlete, 33.4, 4321, 4800)), bike.getId());
		Bike linked = reload(bike);
		assertThat(linked.getHours()).isCloseTo(1.71, within(1e-6)); // 0.5 + 0.01 + 1.2
		assertThat(linked.getRides()).isEqualTo(3);

		activityService.deleteAllActivities(athlete.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(after.getRides()).isEqualTo(0);
	}

	@Test
	void movingTimeFallsBackToElapsedSeconds() {
		// Historical rows (and CSV/data imports) can carry elapsed_seconds without moving time.
		User athlete = newAthlete("gear-hours-elapsed@example.cc");
		Bike bike = newBike(athlete, "Hours Elapsed Bike");
		Activity activity = newActivity(athlete, 0.0, 0, 5400);

		link(reload(activity), bike.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(1.5);
		assertThat(after.getRides()).isEqualTo(1);
	}

	@Test
	void noTimeAtAllAddsOnlyARide() {
		User athlete = newAthlete("gear-hours-notime@example.cc");
		Bike bike = newBike(athlete, "Hours NoTime Bike");
		Activity activity = newActivity(athlete, 0.0, 0, null);

		link(reload(activity), bike.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(0.0);
		assertThat(after.getRides()).isEqualTo(1);
	}

	@Test
	void patchingActivityNameDoesNotTouchGearTotals() {
		// Guard: the mileage delta must stay tied to bike-link changes, not every PATCH.
		User athlete = newAthlete("gear-hours-noop-patch@example.cc");
		Bike bike = newBike(athlete, "Hours Noop Bike", 10.0, 10);
		Activity activity = newActivity(athlete, 40.0, 5400, 5400);
		link(reload(activity), bike.getId());

		activityService.updateActivity(reload(activity), Map.of("name", "Renamed only"));

		Bike after = reload(bike);
		assertThat(after.getHours()).isEqualTo(11.5);
		assertThat(after.getRides()).isEqualTo(11);
	}

	@Test
	void deletingAMarkedDuplicateDoesNotDoubleSubtractItsRetractedContribution() {
		// PR #707 review (finding 1): marking already backed the ride's hours/rides out of the
		// bike; deleting the marked activity must not subtract them a second time - before the
		// fix this landed the counters at -1 ride / -1.5 h.
		User athlete = newAthlete("gear-hours-delete-dup@example.cc");
		Bike bike = newBike(athlete, "Hours Delete-Dup Bike");
		Activity primary = newActivity(athlete, 40.0, 3600, 3600);
		Activity duplicate = newActivity(athlete, 40.0, 5400, 5400);
		link(reload(duplicate), bike.getId());
		activityService.markDuplicate(duplicate.getId(), primary.getId());
		assertThat(reload(bike).getRides()).isZero(); // the link's +1 was retracted by marking

		activityService.deleteActivity(duplicate.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(after.getRides()).isZero();
	}

	@Test
	void swappingBikeWhileMarkedKeepsTotalsUntouchedAndUnmarkRestoresOntoTheNewBike() {
		// PR #707 review (finding 2): a marked activity carries no gear contribution, so a bike
		// swap while marked must move nothing; un-marking later restores the totals onto
		// whatever bike is linked then (here bikeB, not the one marked-against).
		User athlete = newAthlete("gear-hours-swap-marked@example.cc");
		Bike bikeA = newBike(athlete, "Hours SwapMarked A");
		Bike bikeB = newBike(athlete, "Hours SwapMarked B");
		Activity primary = newActivity(athlete, 40.0, 3600, 3600);
		Activity duplicate = newActivity(athlete, 0.0, 5400, 5400);
		link(reload(duplicate), bikeA.getId());
		activityService.markDuplicate(duplicate.getId(), primary.getId());

		link(reload(duplicate), bikeB.getId()); // still marked: no totals move

		assertThat(reload(bikeA).getRides()).isZero();
		assertThat(reload(bikeB).getRides()).isZero();
		assertThat(reload(bikeB).getHours()).isCloseTo(0.0, within(1e-6));

		activityService.unmarkDuplicate(duplicate.getId());

		Bike b = reload(bikeB);
		assertThat(b.getRides()).isEqualTo(1);
		assertThat(b.getHours()).isCloseTo(1.5, within(1e-6)); // restores onto bikeB, the link it has now
		assertThat(reload(bikeA).getRides()).isZero();
	}

	@Test
	void deleteAllExcludesMarkedDuplicatesFromTheBackout() {
		// PR #707 review (finding 1), delete-all twin: the aggregate must skip marked
		// activities - marking already backed their contribution out, counting them here
		// subtracted them twice (bike would end at -0.5 h / -1 ride instead of exactly 0).
		User athlete = newAthlete("gear-hours-delete-all-dup@example.cc");
		Bike bike = newBike(athlete, "Hours DeleteAll-Dup Bike");
		Activity first = newActivity(athlete, 10.0, 1800, 1800);
		Activity second = newActivity(athlete, 20.0, 3600, 3600);
		link(reload(first), bike.getId());
		link(reload(second), bike.getId());
		activityService.markDuplicate(second.getId(), first.getId());
		Bike marked = reload(bike);
		assertThat(marked.getRides()).isEqualTo(1); // the second's own ride retracted by marking
		assertThat(marked.getHours()).isCloseTo(0.5, within(1e-6));

		activityService.deleteAllActivities(athlete.getId());

		Bike after = reload(bike);
		assertThat(after.getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(after.getRides()).isZero();
	}
}
