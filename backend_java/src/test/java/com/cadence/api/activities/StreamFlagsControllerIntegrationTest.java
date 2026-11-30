package com.cadence.api.activities;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Issue #636 (part 1): pins GET .../streams/flags' HTTP binding - the snake_case threshold
 * params and the response's new kinds/multiplier/params/model/skipped fields. Mirrors the flags
 * cases in backend's activities/tests/test_stream_flags_rest.py.
 */
@AutoConfigureMockMvc
class StreamFlagsControllerIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test User");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	/** A 40 s level lock: HR = 2 x cadence. */
	private Activity lockedActivity(User athlete) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Locked run");
		activity.setStartDate(START);
		activity = activityRepository.save(activity);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < 40; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setHeartrate(160);
			record.setCadence(80);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return activity;
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("flags-test", List.of("activities:read"), null, null), Set.of())
				.secret();
	}

	@Test
	void flagsEndpointAppliesThresholdOverridesAndEchoesThem() throws Exception {
		User athlete = newAthlete("java-flags-rest-params@example.cc");
		Activity activity = lockedActivity(athlete);
		String url = "/v1/activities/" + activity.getId() + "/streams/flags";

		mockMvc.perform(get(url).header("Authorization", bearer(athlete)).param("field", "heartrate")
				.param("kind", "cadence_lock"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.segments").isEmpty())
				.andExpect(jsonPath("$.params.tolerance_bpm").value(5.0))
				.andExpect(jsonPath("$.params.spike_adjacent_s").value(10))
				.andExpect(jsonPath("$.model").isEmpty())
				.andExpect(jsonPath("$.skipped").isEmpty());

		mockMvc.perform(get(url).header("Authorization", bearer(athlete)).param("field", "heartrate")
				.param("kind", "cadence_lock").param("lock_min_duration_s", "30"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.segments[0].start_t").value(0))
				.andExpect(jsonPath("$.segments[0].end_t").value(39))
				.andExpect(jsonPath("$.segments[0].reference_confirmed").value(false))
				.andExpect(jsonPath("$.segments[0].kinds[0]").value("cadence_lock"))
				.andExpect(jsonPath("$.segments[0].multiplier").value(2))
				.andExpect(jsonPath("$.params.lock_min_duration_s").value(30));
	}

	@Test
	void anOutOfRangeThresholdIsRejected() throws Exception {
		User athlete = newAthlete("java-flags-rest-bad-param@example.cc");
		Activity activity = lockedActivity(athlete);

		mockMvc.perform(get("/v1/activities/" + activity.getId() + "/streams/flags")
				.header("Authorization", bearer(athlete)).param("field", "heartrate").param("kind", "cadence_lock")
				.param("tolerance_bpm", "999"))
				.andExpect(status().isBadRequest());
	}

	@Test
	void allIsAcceptedOnTheWire() throws Exception {
		User athlete = newAthlete("java-flags-rest-all@example.cc");
		Activity activity = lockedActivity(athlete);

		mockMvc.perform(get("/v1/activities/" + activity.getId() + "/streams/flags")
				.header("Authorization", bearer(athlete)).param("field", "heartrate").param("kind", "all"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.kind").value("all"))
				.andExpect(jsonPath("$.skipped[0]").value("hr_model"));
	}
}
