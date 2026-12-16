package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.activities.ActivityStreamCleanService.StreamCleanResult;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;

/**
 * Issue #698: regression locks for the partition-pruned ts window on the record lookups behind
 * Undo and clean.
 *
 * <p>Two properties are locked, and each needs a different instrument because an unpruned
 * 70-partition scan and a pruned one return identical rows:
 *
 * <ul>
 * <li><b>Never drop seconds.</b> A stream whose second timestamps fall outside the window derived
 * from its own timing (a long pause, a null elapsed_seconds, clock skew) must still be restored /
 * written completely - the bounded probe re-runs unbounded when it comes back short. The spread
 * fixtures below place seconds deliberately far outside any derived window; a change that trusts
 * the window without re-checking turns these red by leaving stale values behind.</li>
 * <li><b>The pruned shape survives.</b> The windowed path must keep reaching SQL as a literal
 * ts range (that is what lets Postgres prune at plan time). {@link RecordingSqlInspector}
 * captures the statements actually issued, so "the lookup kept its ts predicate" is assertable
 * independently of row values - the per-partition fan-out that made Undo expensive was invisible
 * to value-only tests, exactly like the #687 round-trips were invisible to statement-count-less
 * ones.</li>
 * </ul>
 *
 * <p>Run these under a non-UTC zone too (see the workflow's non-UTC step): the window bounds
 * travel as Instant parameters bound under {@code hibernate.jdbc.time_zone=UTC}, and the spread
 * fixtures only prove their point if the comparison stays instant-exact.
 */
@SpringBootTest(properties = {
		"cadence.garmin.encryption-key=MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
		"cadence.threshold-rebuild-jobs.inline=true",
		"spring.jpa.properties.hibernate.session_factory.statement_inspector="
				+ "com.cadence.api.activities.RecordingSqlInspector" })
class RecordTsWindowIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private ActivityStreamPatchService patchService;
	@Autowired
	private ActivityStreamCleanService cleanService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
	@Autowired
	private com.cadence.api.users.UserRepository userRepository;

	private com.cadence.api.users.User athlete(String email) {
		var user = new com.cadence.api.users.User();
		user.setEmail(email);
		user.setName("Window fixture");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	/** count records, one per t in 0..count-1, ts = start plus secondsPerT steps. secondsPerT > 1
	 * spreads the stream's real timestamps far past start + duration - the paused-stream shape
	 * the window must tolerate (via its fallback) without ever dropping seconds. */
	private Activity seed(com.cadence.api.users.User owner, String name, int movingTime, int count,
			long secondsPerT, java.util.function.IntUnaryOperator storedHeartrate) {
		var activity = new Activity();
		activity.setAthlete(owner);
		activity.setSport(Sport.RUN);
		activity.setName(name);
		activity.setDevice("Window fixture");
		activity.setStartDate(START);
		activity.setMovingTime(movingTime);
		activity = activityRepository.save(activity);
		for (int t = 0; t < count; t++) {
			var record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds((long) t * secondsPerT)));
			record.setActivity(activity);
			record.setT(t);
			record.setHeartrate(storedHeartrate.applyAsInt(t));
			recordRepository.save(record);
		}
		return activity;
	}

	private Map<String, Object> originals(int count, java.util.function.IntUnaryOperator originalHeartrate) {
		Map<String, Object> previousValues = new LinkedHashMap<>();
		for (int t = 0; t < count; t++) {
			previousValues.put(String.valueOf(t), originalHeartrate.applyAsInt(t));
		}
		return previousValues;
	}

	private boolean windowed(String normalizedSql) {
		// Either rendering of the range predicate ("ts>=?" or "ts > ?") counts as pruned; only
		// its absence means the unbounded fan-out shape was issued.
		return normalizedSql.contains("ts>");
	}

	private List<String> recordSecondLookups() {
		return RecordingSqlInspector.STATEMENTS.stream()
				.map(sql -> sql.replaceAll("\\s+", "").toLowerCase())
				.filter(sql -> sql.startsWith("select") && sql.contains("record") && sql.contains(".tin("))
				.toList();
	}

	@Test
	void undoRestoresEverySecondWhoseTimestampLiesOutsideTheDerivedWindow() {
		var owner = athlete("java-698-spread-undo@example.cc");
		// 300 seconds spread over 5 wall-clock hours on a 200-moving-second activity: nearly
		// every timestamp falls outside any window this activity's timing could derive.
		var activity = seed(owner, "Spread undo", 200, 300, 60, t -> 170 + t % 20);
		var patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setMode("interpolate");
		patch.setSegments(List.of(List.of(0, 299)));
		patch.setPreviousValues(originals(300, t -> 130 + t % 20));
		patch = streamPatchRepository.saveAndFlush(patch);

		RecordingSqlInspector.STATEMENTS.clear();
		patchService.unpatchStream(activity.getId(), patch.getId());

		var lookups = recordSecondLookups();
		assertThat(lookups).as("bounded probe came back short, so the unbounded retry ran")
				.anyMatch(sql -> !windowed(sql));
		assertThat(lookups).anyMatch(this::windowed);
		var restored = recordRepository.findByActivityIdOrderByT(activity.getId());
		assertThat(restored).hasSize(300);
		assertThat(restored).allSatisfy(record -> assertThat(record.getHeartrate())
				.as("hr at t=" + record.getT()).isEqualTo(130 + record.getT() % 20));
	}

	@Test
	void undoOfAnOrdinaryActivityReadsItsSecondsThroughOneWindowedQuery() {
		var owner = athlete("java-698-window-undo@example.cc");
		var activity = seed(owner, "Windowed undo", 300, 300, 1, t -> 170 + t % 20);
		var patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setMode("interpolate");
		patch.setSegments(List.of(List.of(0, 299)));
		patch.setPreviousValues(originals(300, t -> 130 + t % 20));
		patch = streamPatchRepository.saveAndFlush(patch);

		RecordingSqlInspector.STATEMENTS.clear();
		patchService.unpatchStream(activity.getId(), patch.getId());

		var lookups = recordSecondLookups();
		// One lookup only, and it carries the ts range: with 300 contiguous seconds inside the
		// window the unbounded fan-out must never be issued.
		assertThat(lookups).as("seconds lookup statements during undo").hasSize(1);
		assertThat(lookups.get(0)).contains("ts>");
		var restored = recordRepository.findByActivityIdOrderByT(activity.getId());
		assertThat(restored).allSatisfy(record -> assertThat(record.getHeartrate())
				.as("hr at t=" + record.getT()).isEqualTo(130 + record.getT() % 20));
	}

	@Test
	void cleanKeepsEveryProposedSecondWhenTheirTimestampsLieOutsideTheWindow() {
		var owner = athlete("java-698-spread-clean@example.cc");
		var activity = seed(owner, "Spread clean", 200, 300, 60, t -> t >= 100 && t <= 109 ? 200 : 130);

		RecordingSqlInspector.STATEMENTS.clear();
		StreamCleanResult result = cleanService.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, null, null, false, false);

		assertThat(result.patchId()).as("clean wrote a patch").isNotNull();
		var patch = streamPatchRepository.findById(result.patchId()).orElseThrow();
		// Ten proposed seconds, all of whose timestamps sit outside the window at t>=100 of a
		// 60-seconds-per-step stream: previousValues proving all ten were seen is the point -
		// a dropped second here is a silently unrepaired stream (and an incomplete undo).
		assertThat(patch.getPreviousValues()).as("previousValues covered every proposed second")
				.hasSize(10);
		assertThat(patch.getPreviousValues().values()).containsOnly(200);

		RecordingSqlInspector.STATEMENTS.clear();
		patchService.unpatchStream(activity.getId(), result.patchId());
		assertThat(recordRepository.findByActivityIdOrderByT(activity.getId()))
				.filteredOn(record -> record.getT() >= 100 && record.getT() <= 109)
				.allSatisfy(record -> assertThat(record.getHeartrate()).isEqualTo(200));
	}

	@Test
	void cleanOfAnOrdinaryActivityReadsItsSecondsThroughOneWindowedQuery() {
		var owner = athlete("java-698-window-clean@example.cc");
		var activity = seed(owner, "Windowed clean", 300, 300, 1, t -> t >= 100 && t <= 109 ? 200 : 130);

		RecordingSqlInspector.STATEMENTS.clear();
		StreamCleanResult result = cleanService.cleanStream(activity.getId(), "heartrate",
				List.of(List.of(100, 109)), null, null, null, null, null, false, false);

		assertThat(result.patchId()).isNotNull();
		assertThat(RecordingSqlInspector.STATEMENTS.stream()
				.map(sql -> sql.replaceAll("\\s+", "").toLowerCase())
				.filter(sql -> sql.startsWith("select") && sql.contains("record") && sql.contains(".tin(")).filter(sql -> !windowed(sql)))
						.as("no unbounded seconds read - the window covered the proposal")
						.isEmpty();

		RecordingSqlInspector.STATEMENTS.clear();
		patchService.unpatchStream(activity.getId(), result.patchId());
		assertThat(recordRepository.findByActivityIdOrderByT(activity.getId()))
				.filteredOn(record -> record.getT() >= 100 && record.getT() <= 109)
				.allSatisfy(record -> assertThat(record.getHeartrate()).isEqualTo(200));
	}
}
