package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.common.domain.Sport;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** ActivityRepository.findBikeGearTotalsByIds binds the import's new-activity ids as one Postgres
 * array, so an import of any size stays a single bind parameter. A JPQL "in :ids" expanded to one
 * bind per id and would fail past the wire protocol's 16-bit parameter count. */
class ActivityBikeGearTotalsByIdsIntegrationTest extends IntegrationTest {

	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private BikeRepository bikeRepository;

	private Activity newBikeActivity(User athlete, Bike bike, String name, int movingTime, Integer elapsedSeconds) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName(name);
		activity.setStartDate(Instant.parse("2026-01-03T07:00:00Z"));
		activity.setMovingTime(movingTime);
		activity.setElapsedSeconds(elapsedSeconds);
		activity.setBike(bike);
		return activityRepository.save(activity);
	}

	@Test
	void findsTheRequestedBikeActivitiesFromAnArrayFarPastTheBindLimit() {
		User athlete = new User();
		athlete.setEmail("gear-totals-by-ids@example.cc");
		athlete.setName("Gear totals by ids");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);

		Bike bike = new Bike();
		bike.setAthlete(athlete);
		bike.setName("Gear totals by ids bike");
		bike = bikeRepository.save(bike);

		Activity moving = newBikeActivity(athlete, bike, "Gear totals by ids moving", 3600, 3700);
		Activity elapsedOnly = newBikeActivity(athlete, bike, "Gear totals by ids elapsed", 0, 1800);
		Activity duplicate = newBikeActivity(athlete, bike, "Gear totals by ids duplicate", 900, 900);
		duplicate.setPrimaryActivity(moving);
		activityRepository.save(duplicate);
		Activity unrequested = newBikeActivity(athlete, bike, "Gear totals by ids unrequested", 600, 600);

		// 70,000 ids: past both the 32,767 and 65,535 bind-count ceilings.
		List<String> ids = new ArrayList<>();
		for (int i = 0; i < 70_000; i++) {
			ids.add("act_missing" + i);
		}
		ids.add(moving.getId());
		ids.add(elapsedOnly.getId());
		ids.add(duplicate.getId());

		List<Object[]> rows = activityRepository.findVisibleBikeGearRowsByIds(ids.toArray(String[]::new));

		assertThat(rows).hasSize(2); // the duplicate and the unrequested activity are left out
		String bikeId = bike.getId();
		assertThat(rows).allSatisfy(row -> assertThat(row[0]).isEqualTo(bikeId));
		assertThat(rows.stream().map(row -> ((Number) row[3]).intValue()))
				.containsExactlyInAnyOrder(3600, 1800); // moving time, else elapsed seconds
		assertThat(unrequested.getId()).isNotIn(ids);
	}
}
