package com.cadence.api.gear;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.gear.dto.ComponentCreateRequest;
import com.cadence.api.gear.dto.ComponentUpdateRequest;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** Issue #690 at the GearService/GearMileageService seam: create-with-past-installed_on
 * backfills the part's totals from the visible rides on that bike since the fitting date
 * (duplicate-marked rides excluded), one-per-type keeps a slot single unless MULTI_ALLOWED,
 * and a fitting-date edit re-runs the totals over the changed window. Service-level like
 * ShoeServiceCreateTest; the same component-side rounding discipline as #689. */
class GearServiceComponentIntegrationTest extends IntegrationTest {

	@Autowired
	private GearService gearService;
	@Autowired
	private GearMileageService gearMileageService;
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

	/** A ride built with its bike already set - the import/deleteAll shape, where no
	 * incremental link delta ran, so backfill is the part's only chance to see it. */
	/** A ride built with its bike already set - the import/create-backfill shape, where no
	 * incremental link delta ran, so backfill is the part's only chance to see it. */
	private Activity newBikeAtCreationRide(User athlete, Bike bike, double distanceKm, int seconds, String isoDate) {
		Activity activity = newRide(athlete, distanceKm, seconds, isoDate);
		activity.setBike(bike);
		return activityRepository.save(activity);
	}

	private Activity newRide(User athlete, double distanceKm, int seconds, String isoDate) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Backfill session");
		activity.setStartDate(Instant.parse(isoDate));
		activity.setDistanceKm(distanceKm);
		activity.setMovingTime(seconds);
		activity.setElapsedSeconds(seconds);
		return activityRepository.save(activity);
	}

	/** Link a bike-less ride through updateActivity - the incremental shape, so the gear
	 * delta actually runs (linking the same bike it already has is a no-op by design). */
	private Activity linkedRide(User athlete, Bike bike, double distanceKm, int seconds, String isoDate) {
		Activity activity = newRide(athlete, distanceKm, seconds, isoDate);
		link(activity, bike.getId());
		return activity;
	}

	private Component newChain(User athlete, String name, Bike bike, LocalDate from, LocalDate to) {
		Component component = new Component();
		component.setAthlete(athlete);
		component.setType("chain");
		component.setName(name);
		component = componentRepository.save(component);
		ComponentInstallation installation = new ComponentInstallation();
		installation.setComponent(component);
		installation.setBike(bike);
		installation.setInstalledOn(from);
		installation.setRemovedOn(to);
		installationRepository.save(installation);
		return component;
	}

	private Component reload(Component component) {
		return componentRepository.findById(component.getId()).orElseThrow();
	}

	private void link(Activity activity, String bikeId) {
		activityService.updateActivity(activityRepository.findById(activity.getId()).orElseThrow(),
				Map.of("bike_id", bikeId));
	}

	private ComponentCreateRequest createRequest(String type, Bike bike, LocalDate installedOn) {
		return new ComponentCreateRequest("Service Test Part", type, "", "", null, null, null, null,
				bike.getId(), installedOn);
	}

	@Test
	void createWithPastInstalledOnBackfillsTotalsFromEarlierRides() {
		// The issue's rounding case: 50 km + 0 km over 3600 s + 1800 s -> 50 km, 1.5 h, 2 rides.
		User athlete = newAthlete("cmp690-create-backfill@example.cc");
		Bike bike = newBike(athlete, "Create Backfill Bike");
		newBikeAtCreationRide(athlete, bike, 50.0, 3600, "2026-01-05T08:00:00Z");
		newBikeAtCreationRide(athlete, bike, 0.0, 1800, "2026-01-06T08:00:00Z");

		Component chain = gearService.createComponent(athlete,
				createRequest("chain", bike, LocalDate.of(2026, 1, 1)), null);

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(50);
		assertThat(after.getHours()).isCloseTo(1.5, within(1e-6));
		assertThat(after.getRides()).isEqualTo(2);
	}

	@Test
	void backfillAddsOnTopOfManualStartingKm() {
		// The Django test_backfill_adds_on_top_of_manual_starting_km twin: a used part
		// registered with its carried-in km gets the window's rides ADDED on top, in one
		// transaction where the entity is still being assembled (the shape the live
		// createComponent path uses).
		User athlete = newAthlete("cmp690-backfill-on-top@example.cc");
		Bike bike = newBike(athlete, "Backfill On Top Bike");
		newBikeAtCreationRide(athlete, bike, 40.4, 5400, "2026-01-10T08:00:00Z");

		Component chain = gearService.createComponent(athlete, new ComponentCreateRequest("Used chain", "chain",
				"", "", 100, null, null, null, bike.getId(), LocalDate.of(2026, 1, 1)), null);

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(140); // round(40.4) = 40 on top of the seeded 100
		assertThat(after.getHours()).isCloseTo(1.5, within(1e-6));
		assertThat(after.getRides()).isEqualTo(1);
	}

	@Test
	void backfillExcludesADuplicateMarkedRide() {
		// The query is "visible rows only" - a marked duplicate contributes to no component,
		// so a backfill covering its date must leave the totals at the visible sum.
		User athlete = newAthlete("cmp690-backfill-dup@example.cc");
		Bike bike = newBike(athlete, "Backfill Dup Bike");
		Activity primary = newBikeAtCreationRide(athlete, bike, 50.0, 3600, "2026-01-05T08:00:00Z");
		Activity duplicate = newBikeAtCreationRide(athlete, bike, 10.0, 1200, "2026-01-06T08:00:00Z");
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);

		Component chain = gearService.createComponent(athlete,
				createRequest("chain", bike, LocalDate.of(2026, 1, 1)), null);

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(50); // the marked 10 km ride never enters
		assertThat(after.getRides()).isEqualTo(1); // ...and neither does its ride count
	}

	@Test
	void secondChainOnTheSameBikeOverlappingDatesIsRejected() {
		// One-per-type: a chain is a slot, not a consumable. Fitting a second one over the
		// first one's open window is a 409 (ConflictException at the service seam).
		User athlete = newAthlete("cmp690-type-conflict@example.cc");
		Bike bike = newBike(athlete, "Type Conflict Bike");
		newChain(athlete, "Conflict Chain One", bike, LocalDate.of(2026, 1, 1), null);

		assertThatThrownBy(() -> gearService.createComponent(athlete,
				createRequest("chain", bike, LocalDate.of(2026, 2, 1)), null))
				.isInstanceOf(ConflictException.class);

		assertThat(componentRepository.findByAthleteIdOrderByIdDesc(athlete.getId()))
				.hasSize(1); // the rejected create rolled back entirely
	}

	@Test
	void multiAllowedTypesMayBeFittedTwice() {
		// inner_tube is MULTI_ALLOWED - a rider carries spares. (Same-bike same-type stacking
		// for exempt types is the documented exemption, so this must not conflict.)
		User athlete = newAthlete("cmp690-multi-allowed@example.cc");
		Bike bike = newBike(athlete, "Multi Allowed Bike");

		gearService.createComponent(athlete, createRequest("inner_tube", bike, LocalDate.of(2026, 1, 1)), null);
		Component second = gearService.createComponent(athlete,
				createRequest("inner_tube", bike, LocalDate.of(2026, 1, 1)), null);

		assertThat(second.getId()).isNotNull();
		assertThat(componentRepository.findByAthleteIdOrderByIdDesc(athlete.getId())).hasSize(2);
	}

	@Test
	void sameTypeOnNonOverlappingWindowsIsAllowed() {
		// Sequential parts on one slot: [Jan 1, Mar 1) then [Mar 15, open) never coexisted.
		User athlete = newAthlete("cmp690-type-sequential@example.cc");
		Bike bike = newBike(athlete, "Sequential Type Bike");
		newChain(athlete, "Sequential Chain One", bike, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 3, 1));

		Component successor = gearService.createComponent(athlete,
				createRequest("chain", bike, LocalDate.of(2026, 3, 15)), null);

		assertThat(successor.getId()).isNotNull();
	}

	@Test
	void sameTypeOnADifferentBikeIsAllowed() {
		// One-per-type is per bike: a chain per bike is normal.
		User athlete = newAthlete("cmp690-type-twobikes@example.cc");
		Bike bikeA = newBike(athlete, "Two Bikes A");
		Bike bikeB = newBike(athlete, "Two Bikes B");
		newChain(athlete, "Two Bikes Chain A", bikeA, LocalDate.of(2026, 1, 1), null);

		Component onB = gearService.createComponent(athlete,
				createRequest("chain", bikeB, LocalDate.of(2026, 1, 1)), null);

		assertThat(onB.getId()).isNotNull();
	}

	@Test
	void unknownComponentTypeIsRejected() {
		User athlete = newAthlete("cmp690-type-unknown@example.cc");
		Bike bike = newBike(athlete, "Unknown Type Bike");

		assertThatThrownBy(() -> gearService.createComponent(athlete,
				createRequest("groupset", bike, LocalDate.of(2026, 1, 1)), null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void movingFittingDateForwardRetractsTheSkippedOverRides() {
		// Window shift = retract from the dates the window left behind, exactly; the rides in
		// the overlap stay counted once either way.
		User athlete = newAthlete("cmp690-shift-forward@example.cc");
		Bike bike = newBike(athlete, "Shift Forward Bike");
		Component chain = newChain(athlete, "Shift Forward Chain", bike, LocalDate.of(2026, 1, 1), null);
		Activity ride = linkedRide(athlete, bike, 40.0, 3600, "2026-01-10T08:00:00Z");
		assertThat(reload(chain).getRides()).isEqualTo(1); // ride inside [Jan 1, ...)

		gearService.updateComponent(reload(chain), new ComponentUpdateRequest(null, null, null, null, null,
				null, null, null, LocalDate.of(2026, 1, 20), null)); // window starts after the ride

		Component after = reload(chain);
		assertThat(after.getKm()).isZero();
		assertThat(after.getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(after.getRides()).isZero();
	}

	@Test
	void movingFittingDateBackwardsAddsTheNewlyCoveredRides() {
		// The same seam in the other direction: extending the window into earlier dates feeds
		// it the rides it now covers (built at creation, so no incremental delta ran).
		User athlete = newAthlete("cmp690-shift-backward@example.cc");
		Bike bike = newBike(athlete, "Shift Backward Bike");
		Component chain = newChain(athlete, "Shift Backward Chain", bike, LocalDate.of(2026, 1, 15), null);
		Activity ride = linkedRide(athlete, bike, 40.0, 3600, "2026-01-10T08:00:00Z");
		assertThat(reload(chain).getRides()).isZero(); // ride predates the window

		gearService.updateComponent(reload(chain), new ComponentUpdateRequest(null, null, null, null, null,
				null, null, null, LocalDate.of(2026, 1, 5), null)); // window extended back over it

		Component after = reload(chain);
		assertThat(after.getKm()).isEqualTo(40);
		assertThat(after.getHours()).isCloseTo(1.0, within(1e-6));
		assertThat(after.getRides()).isEqualTo(1);
	}

	@Test
	void retiringOnADateClosesTheWindowForLaterRides() {
		// Day == retired_on already excludes (removedOn is exclusive); a ride after it
		// contributes nothing once the open window is closed.
		User athlete = newAthlete("cmp690-retire-window@example.cc");
		Bike bike = newBike(athlete, "Retire Window Bike");
		Component chain = newChain(athlete, "Retire Window Chain", bike, LocalDate.of(2026, 1, 1), null);
		Activity early = linkedRide(athlete, bike, 20.0, 1800, "2026-01-05T08:00:00Z");
		assertThat(reload(chain).getRides()).isEqualTo(1);

		gearService.updateComponent(reload(chain), new ComponentUpdateRequest(null, null, null, null, null,
				null, null, null, null, LocalDate.of(2026, 1, 15))); // retired_on closes it

		linkedRide(athlete, bike, 25.0, 1800, "2026-01-15T08:00:00Z");
		linkedRide(athlete, bike, 30.0, 1800, "2026-01-16T08:00:00Z");

		Component after = reload(chain);
		assertThat(after.getRides()).isEqualTo(1); // neither post-retirement ride counted
		assertThat(after.getKm()).isEqualTo(20);
		assertThat(after.getHours()).isCloseTo(0.5, within(1e-6));
	}

	@Test
	void importAggregatorGivesAComponentItsInWindowRowsAndBacksThemOutExactly() {
		// The two ImportReader component branches at service level (the pipeline itself cannot
		// produce them: an imported activity can only link to a bike created in the same file,
		// so neither a pre-existing component nor a fresh one ever sees a pre-existing ride
		// through the file). addComponentTotals matches rows per window, one aggregated delta
		// per component; removeComponentTotals with the same rows cancels to zero.
		User athlete = newAthlete("cmp690-aggregator-cancel@example.cc");
		Bike bike = newBike(athlete, "Aggregator Bike");
		Component chain = newChain(athlete, "Aggregator Chain", bike, LocalDate.of(2026, 1, 1),
				LocalDate.of(2026, 2, 1));

		List<GearMileageService.RideRow> rows = List.of(
				new GearMileageService.RideRow(bike.getId(), LocalDate.of(2026, 1, 5), 50.0, 3600),
				new GearMileageService.RideRow(bike.getId(), LocalDate.of(2026, 1, 6), 0.0, 1800),
				new GearMileageService.RideRow(bike.getId(), LocalDate.of(2026, 2, 5), 99.0, 3600), // past removedOn
				new GearMileageService.RideRow(null, LocalDate.of(2026, 1, 7), 10.0, 600)); // bike-less

		gearMileageService.addComponentTotals(List.of(reload(chain)), rows);

		Component added = reload(chain);
		assertThat(added.getKm()).isEqualTo(50); // only the two in-window rows
		assertThat(added.getHours()).isCloseTo(1.5, within(1e-6));
		assertThat(added.getRides()).isEqualTo(2);

		gearMileageService.removeComponentTotals(rows);

		Component cancelled = reload(chain);
		assertThat(cancelled.getKm()).isZero();
		assertThat(cancelled.getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(cancelled.getRides()).isZero();
	}
}
