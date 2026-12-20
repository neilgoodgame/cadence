package com.cadence.api.gear;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.Collections;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** Issue #690: components join every path that already moves bike totals - link/unlink/swap,
 * duplicate mark/unmark, delete, delete-all - and key on the (bike, date) installation window:
 * a ride counts for every component whose window covers the bike and date it was on
 * (installedOn <= date < removedOn). Mirrors the ActivityServiceGearHoursTest/#689 set one
 * level down: these tests assert the component counters cancel exactly, which is the invariant. */
class ComponentMileageSyncIntegrationTest extends IntegrationTest {

	@Autowired
	private ActivityService activityService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private BikeRepository bikeRepository;
	@Autowired
	private ComponentRepository componentRepository;
	@Autowired
	private ComponentInstallationRepository installationRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Bike newBike(User athlete, String name) {
		Bike bike = new Bike();
		bike.setAthlete(athlete);
		bike.setName(name);
		return bikeRepository.save(bike);
	}

	private Component newComponent(User athlete, String type, String name) {
		Component component = new Component();
		component.setAthlete(athlete);
		component.setType(type);
		component.setName(name);
		return componentRepository.save(component);
	}

	private void fit(Component component, Bike bike, LocalDate from, LocalDate to) {
		ComponentInstallation installation = new ComponentInstallation();
		installation.setComponent(component);
		installation.setBike(bike);
		installation.setInstalledOn(from);
		installation.setRemovedOn(to);
		installationRepository.save(installation);
	}

	private Activity newRide(User athlete, double distanceKm, int seconds, String isoDate) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Component sync session");
		activity.setStartDate(Instant.parse(isoDate));
		activity.setDistanceKm(distanceKm);
		activity.setMovingTime(seconds);
		activity.setElapsedSeconds(seconds);
		return activityRepository.save(activity);
	}

	private void link(Activity activity, String bikeId) {
		activityService.updateActivity(activityRepository.findById(activity.getId()).orElseThrow(),
				Map.of("bike_id", bikeId));
	}

	private void unlink(Activity activity) {
		activityService.updateActivity(activityRepository.findById(activity.getId()).orElseThrow(),
				Collections.singletonMap("bike_id", null));
	}

	private Component reload(Component component) {
		return componentRepository.findById(component.getId()).orElseThrow();
	}

	@Test
	void linkingARideAddsToComponentsWhoseWindowCoversTheBikeAndDateAndUnlinkingCancelsExactly() {
		// A pre-seeded counter (manually maintained / carried over by import) must survive:
		// only the ride's own rounded delta travels, and unlinking restores the seed exactly.
		User athlete = newAthlete("cmp690-sync-link@example.cc");
		Bike bike = newBike(athlete, "Sync Link Bike");
		Component chain = newComponent(athlete, "chain", "Sync Link Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		chain.setKm(10);
		chain.setHours(3.0);
		chain.setRides(2);
		componentRepository.save(chain);
		Activity ride = newRide(athlete, 42.0, 4200, "2026-06-10T08:00:00Z");

		link(ride, bike.getId());

		Component linked = reload(chain);
		assertThat(linked.getKm()).isEqualTo(52); // seed 10 + round(42)
		assertThat(linked.getHours()).isEqualTo(4.17); // seed 3.0 + round(4200 s) = 1.17 h
		assertThat(linked.getRides()).isEqualTo(3);

		unlink(ride);

		Component unlinked = reload(chain);
		assertThat(unlinked.getKm()).isEqualTo(10);
		assertThat(unlinked.getHours()).isEqualTo(3.0); // the exact cancel - the invariant
		assertThat(unlinked.getRides()).isEqualTo(2);
	}

	@Test
	void relinkingRestoresTheIdenticalContribution() {
		// Unlink + relink must replay the same delta, not drift.
		User athlete = newAthlete("cmp690-sync-relink@example.cc");
		Bike bike = newBike(athlete, "Sync Relink Bike");
		Component chain = newComponent(athlete, "chain", "Sync Relink Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		Activity ride = newRide(athlete, 20.0, 1800, "2026-06-10T08:00:00Z");
		link(ride, bike.getId());
		Component first = reload(chain);
		assertThat(first.getKm()).isEqualTo(20);
		assertThat(first.getHours()).isEqualTo(0.5);
		assertThat(first.getRides()).isEqualTo(1);

		unlink(ride);
		link(ride, bike.getId());

		Component again = reload(chain);
		assertThat(again.getKm()).isEqualTo(first.getKm());
		assertThat(again.getHours()).isEqualTo(first.getHours());
		assertThat(again.getRides()).isEqualTo(first.getRides());
	}

	@Test
	void windowBoundariesRideOnInstalledOnDayCountsOneDayBeforeItAndOnRemovedOnDayDoesNot() {
		// Window semantics: installedOn <= date < removedOn.
		User athlete = newAthlete("cmp690-sync-boundaries@example.cc");
		Bike bike = newBike(athlete, "Sync Boundary Bike");
		Component chain = newComponent(athlete, "chain", "Sync Boundary Chain");
		fit(chain, bike, LocalDate.of(2026, 6, 10), LocalDate.of(2026, 6, 20));
		Activity before = newRide(athlete, 10.0, 600, "2026-06-09T08:00:00Z");
		Activity onInstallDay = newRide(athlete, 11.0, 600, "2026-06-10T08:00:00Z");
		Activity lastInWindow = newRide(athlete, 12.0, 600, "2026-06-19T08:00:00Z");
		Activity onRemovedDay = newRide(athlete, 13.0, 600, "2026-06-20T08:00:00Z");

		link(before, bike.getId());
		assertThat(reload(chain).getRides()).isZero(); // day before installed_on: outside

		link(onInstallDay, bike.getId());
		Component installed = reload(chain);
		assertThat(installed.getRides()).isEqualTo(1); // date == installed_on: inside
		assertThat(installed.getKm()).isEqualTo(11);

		link(lastInWindow, bike.getId());
		Component last = reload(chain);
		assertThat(last.getRides()).isEqualTo(2);
		assertThat(last.getKm()).isEqualTo(23);

		link(onRemovedDay, bike.getId());
		Component removed = reload(chain);
		assertThat(removed.getRides()).isEqualTo(2); // date == removed_on: excluded
		assertThat(removed.getKm()).isEqualTo(23);
		assertThat(removed.getHours()).isEqualTo(0.34); // two x round(600 s) = 0.17 h each, no third add
	}

	@Test
	void rideCountsOnlyForTheBikeThePartWasOnThatDay() {
		// The part moved from bike A to bike B mid-June: a ride on B before the move sees no
		// window at all (B-window starts Jun 10), a ride whose bike CHANGES onto A mid-window
		// contributes exactly once via the change, and a ride on B after the move uses the
		// B window.
		User athlete = newAthlete("cmp690-sync-crossbike@example.cc");
		Bike bikeA = newBike(athlete, "Sync Cross A");
		Bike bikeB = newBike(athlete, "Sync Cross B");
		Component chain = newComponent(athlete, "chain", "Sync Cross Chain");
		fit(chain, bikeA, LocalDate.of(2026, 6, 1), LocalDate.of(2026, 6, 10));
		fit(chain, bikeB, LocalDate.of(2026, 6, 10), null);
		Activity earlyOnB = newRide(athlete, 30.0, 1800, "2026-06-05T08:00:00Z");
		Activity swapped = newRide(athlete, 40.0, 3600, "2026-06-05T09:00:00Z");
		Activity lateOnB = newRide(athlete, 50.0, 3600, "2026-06-15T08:00:00Z");

		link(earlyOnB, bikeB.getId());
		assertThat(reload(chain).getRides()).isZero(); // on B before its B-window opened

		link(swapped, bikeB.getId());
		assertThat(reload(chain).getRides()).isZero(); // same: B outside every window

		swapped = activityRepository.findById(swapped.getId()).orElseThrow();
		activityService.updateActivity(swapped, Map.of("bike_id", bikeA.getId()));
		Component viaA = reload(chain);
		assertThat(viaA.getRides()).isEqualTo(1); // the swap is one add onto the A window
		assertThat(viaA.getKm()).isEqualTo(40);
		assertThat(viaA.getHours()).isEqualTo(1.0);

		link(lateOnB, bikeB.getId());
		Component done = reload(chain);
		assertThat(done.getRides()).isEqualTo(2); // B-window contribution after the move
		assertThat(done.getKm()).isEqualTo(90);
		assertThat(done.getHours()).isEqualTo(2.0);
	}

	@Test
	void zeroDistanceTrainerRideStillAddsHoursAndARide() {
		// The #689 rule components inherit: every bike-linked activity is one ride, and the
		// time counts even with no distance (km delta stays 0).
		User athlete = newAthlete("cmp690-sync-trainer@example.cc");
		Bike bike = newBike(athlete, "Sync Trainer Bike");
		Component chain = newComponent(athlete, "chain", "Sync Trainer Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		chain.setKm(50);
		componentRepository.save(chain);
		Activity trainer = newRide(athlete, 0.0, 5400, "2026-06-10T08:00:00Z");

		link(trainer, bike.getId());

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(50); // no distance to add
		assertThat(after.getHours()).isEqualTo(1.5); // 5400 s of trainer time
		assertThat(after.getRides()).isEqualTo(1); // a Zwift session is still a ride
	}

	@Test
	void markingADuplicateRetractsTheComponentContributionAndUnmarkingRestoresIt() {
		// #690 twin of the #498 bike-mileage rule: a duplicate contributes to no component
		// either, and un-marking restores it onto whatever window still covers the date.
		User athlete = newAthlete("cmp690-sync-dupmark@example.cc");
		Bike bike = newBike(athlete, "Sync DupMark Bike");
		Component chain = newComponent(athlete, "chain", "Sync DupMark Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		Activity primary = newRide(athlete, 40.0, 3600, "2026-06-10T07:00:00Z");
		Activity duplicate = newRide(athlete, 40.0, 4200, "2026-06-10T08:00:00Z");
		link(primary, bike.getId());
		link(duplicate, bike.getId());
		Component both = reload(chain);
		assertThat(both.getRides()).isEqualTo(2);
		assertThat(both.getHours()).isCloseTo(2.17, org.assertj.core.api.Assertions.within(1e-6));

		activityService.markDuplicate(duplicate.getId(), primary.getId());

		Component retracted = reload(chain);
		assertThat(retracted.getRides()).isEqualTo(1); // the second's contribution backed out
		assertThat(retracted.getHours()).isCloseTo(1.0, org.assertj.core.api.Assertions.within(1e-6));

		activityService.unmarkDuplicate(duplicate.getId());

		Component restored = reload(chain);
		assertThat(restored.getRides()).isEqualTo(2);
		assertThat(restored.getHours()).isCloseTo(2.17, org.assertj.core.api.Assertions.within(1e-6));
	}

	@Test
	void deletingAMarkedDuplicateDoesNotDoubleRetractTheComponentTotals() {
		// PR #707 review (finding 1) component twin: marking already backed the ride out of
		// the component; deleting the marked activity must not subtract a second time.
		User athlete = newAthlete("cmp690-sync-delete-marked@example.cc");
		Bike bike = newBike(athlete, "Sync DelMark Bike");
		Component chain = newComponent(athlete, "chain", "Sync DelMark Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		Activity primary = newRide(athlete, 40.0, 3600, "2026-06-10T07:00:00Z");
		Activity duplicate = newRide(athlete, 0.0, 5400, "2026-06-10T08:00:00Z");
		link(primary, bike.getId());
		link(duplicate, bike.getId());
		activityService.markDuplicate(duplicate.getId(), primary.getId());
		Component marked = reload(chain);
		assertThat(marked.getRides()).isEqualTo(1); // the mark retracted the second ride

		activityService.deleteActivity(duplicate.getId());

		Component after = reload(chain);
		assertThat(after.getRides()).isEqualTo(1); // no second retract
		assertThat(after.getHours()).isCloseTo(1.0, org.assertj.core.api.Assertions.within(1e-6));
	}

	@Test
	void swappingTheBikeWhileMarkedMovesNothingAndUnmarkRestoresOntoTheNewBikesComponent() {
		// PR #707 review (finding 2) component twin: a marked activity carries no gear
		// contribution, so the swap must touch no component; un-marking restores onto the
		// component fitted on whatever bike is linked then.
		User athlete = newAthlete("cmp690-sync-swap-marked@example.cc");
		Bike bikeA = newBike(athlete, "Sync SwapMark A");
		Bike bikeB = newBike(athlete, "Sync SwapMark B");
		Component chainA = newComponent(athlete, "chain", "Sync SwapMark Chain A");
		Component chainB = newComponent(athlete, "cassette", "Sync SwapMark Cassette B");
		fit(chainA, bikeA, LocalDate.of(2026, 1, 1), null);
		fit(chainB, bikeB, LocalDate.of(2026, 1, 1), null);
		Activity primary = newRide(athlete, 40.0, 3600, "2026-06-10T07:00:00Z");
		Activity ride = newRide(athlete, 40.0, 3600, "2026-06-10T08:00:00Z");
		link(ride, bikeA.getId());
		assertThat(reload(chainA).getRides()).isEqualTo(1);
		activityService.markDuplicate(ride.getId(), primary.getId());
		assertThat(reload(chainA).getRides()).isZero(); // marking retracted it from chainA

		ride = activityRepository.findById(ride.getId()).orElseThrow();
		activityService.updateActivity(ride, Map.of("bike_id", bikeB.getId()));

		assertThat(reload(chainA).getRides()).isZero();
		assertThat(reload(chainB).getRides()).isZero(); // still marked: the swap moves nothing

		activityService.unmarkDuplicate(ride.getId());

		Component restoredB = reload(chainB);
		assertThat(restoredB.getRides()).isEqualTo(1); // restored onto the bike it is on now
		assertThat(restoredB.getHours()).isCloseTo(1.0, org.assertj.core.api.Assertions.within(1e-6));
		assertThat(reload(chainA).getRides()).isZero();
	}

	@Test
	void deleteAllActivitiesCancelsComponentTotalsBackToTheirSeed() {
		// #690 twin of the #689 delete-all discipline: the aggregate backout is built from the
		// same per-activity rounded values (and the same rolling re-round), so over awkward
		// distances/durations the component lands exactly back on its manual seed.
		User athlete = newAthlete("cmp690-sync-deleteall@example.cc");
		Bike bike = newBike(athlete, "Sync DeleteAll Bike");
		Component chain = newComponent(athlete, "chain", "Sync DeleteAll Chain");
		fit(chain, bike, LocalDate.of(2026, 1, 1), null);
		chain.setKm(5);
		chain.setHours(2.5);
		chain.setRides(3);
		componentRepository.save(chain);
		link(newRide(athlete, 10.0, 1800, "2026-06-10T08:00:00Z"), bike.getId());
		link(newRide(athlete, 0.2, 37, "2026-06-11T08:00:00Z"), bike.getId()); // rounds to 0 km, 0.01 h
		link(newRide(athlete, 33.4, 4321, "2026-06-12T08:00:00Z"), bike.getId()); // 33 km, 1.2 h

		Component linked = reload(chain);
		assertThat(linked.getKm()).isEqualTo(48); // 5 + 10 + 0 + 33
		assertThat(linked.getHours()).isCloseTo(4.21, org.assertj.core.api.Assertions.within(1e-6)); // 2.5 + 0.5 + 0.01 + 1.2
		assertThat(linked.getRides()).isEqualTo(6);

		activityService.deleteAllActivities(athlete.getId());

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(5);
		assertThat(after.getHours()).isCloseTo(2.5, org.assertj.core.api.Assertions.within(1e-6));
		assertThat(after.getRides()).isEqualTo(3);
	}
}
