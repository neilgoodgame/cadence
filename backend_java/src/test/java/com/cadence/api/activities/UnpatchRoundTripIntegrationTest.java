package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.support.IntegrationTest;
import jakarta.persistence.EntityManagerFactory;
import java.util.LinkedHashMap;
import java.util.Map;
import org.hibernate.engine.spi.SessionFactoryImplementor;
import org.hibernate.stat.Statistics;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;

/**
 * Issue #687: a regression lock on the SHAPE of the undo write, not just its result.
 *
 * <p>The functional tests in {@link StreamPatchServiceIntegrationTest} would pass with the old
 * per-row restore too - the old code was correct, it was slow: staging's 889-row Undo serialized
 * ~1000 database round-trips (one UPDATE per second, plus reads and commits), and on RDS latency
 * with a memory-capped container that cost 13.5 s, during which every overlapping read answered
 * from the pre-undo snapshot. Only a statement count can tell "889 round-trips" apart from "a
 * handful", so this class runs one undo under Hibernate statistics and caps the count. The cap is
 * deliberately generous (the bulk path measures ~20): it exists to catch a return to per-second
 * writes, where the count would jump by ~900, not to police a handful of extra reads.
 *
 * <p>{@code hibernate.generate_statistics=true} lives here rather than on the shared
 * {@link IntegrationTest} base so the flag only ever applies to this one-test class. Note this
 * class would NOT have caught the timezone bug found in review - an undo whose bulk UPDATE matches
 * zero rows is cheap too - correctness under a non-UTC JVM zone is the value-asserting tests'
 * job in {@link StreamPatchServiceIntegrationTest}, which are red for that bug. Run them
 * non-UTC with
 * {@code TZ=Europe/London JAVA_TOOL_OPTIONS="-Duser.timezone=Europe/London" ./gradlew
 * integrationTest --rerun} (TZ alone is not enough: the JDBC driver reads the JVM default zone).
 */
@SpringBootTest(properties = {
		"cadence.garmin.encryption-key=MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
		"cadence.threshold-rebuild-jobs.inline=true",
		"spring.jpa.properties.hibernate.generate_statistics=true" })
class UnpatchRoundTripIntegrationTest extends IntegrationTest {

	private static final java.time.Instant START = java.time.Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private ActivityStreamPatchService streamPatchService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
	@Autowired
	private com.cadence.api.users.UserRepository userRepository;
	@Autowired
	private EntityManagerFactory entityManagerFactory;

	@Test
	void an889SecondUndoStopsIssuingPerSecondStatements() {
		var athlete = new com.cadence.api.users.User();
		athlete.setEmail("java-undo-roundtrips@example.cc");
		athlete.setName("Round-trips");
		athlete.setPassword("irrelevant-for-this-test");
		userRepository.save(athlete);

		var activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(com.cadence.api.common.domain.Sport.BIKE);
		activity.setName("Undo round-trips");
		activity.setDevice("Counter fixture");
		activity.setStartDate(START);
		activity = activityRepository.save(activity);

		// The staging shape: 889 patched seconds whose stored values all differ from their
		// originals, so the undo genuinely writes every one of them - nothing skips the
		// bulk UPDATE by being an unchanged value.
		Map<String, Object> previousValues = new LinkedHashMap<>();
		for (int t = 0; t < 889; t++) {
			var record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			int original = 140 + t % 20;
			record.setHeartrate(original + 40);
			recordRepository.save(record);
			previousValues.put(String.valueOf(t), original);
		}
		var patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setMode("interpolate");
		patch.setSegments(java.util.List.of(java.util.List.of(0, 888)));
		patch.setPreviousValues(previousValues);
		patch = streamPatchRepository.saveAndFlush(patch);

		Statistics statistics = entityManagerFactory.unwrap(SessionFactoryImplementor.class).getStatistics();
		// The spring.jpa property above is what turns counting on; assert that rather than
		// forcing it here, so the cap below can never vacuously pass over disabled statistics
		// (a disabled getPrepareStatementCount() answers 0, which is below any cap).
		assertThat(statistics.isStatisticsEnabled()).as("hibernate.generate_statistics").isTrue();
		statistics.clear();

		streamPatchService.unpatchStream(activity.getId(), patch.getId());

		assertThat(statistics.getPrepareStatementCount()).as("database statements for one undo")
				.isLessThan(150);
	}
}
