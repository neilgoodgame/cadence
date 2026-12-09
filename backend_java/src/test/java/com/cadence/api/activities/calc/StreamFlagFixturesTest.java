package com.cadence.api.activities.calc;

import static org.assertj.core.api.Assertions.assertThat;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.json.JsonMapper;

/**
 * Issue #636 (part 1): runs each detector over the shared JSON fixtures - stream-flag-fixtures/ is
 * a byte-identical copy of backend's activities/tests/fixtures/stream_flags/ (written by its
 * generate.py), so both backends are held to identical inputs and expected segments. A failure
 * after a deliberate change to either implementation means porting the change to the other - never
 * editing a fixture's expected value by hand.
 */
class StreamFlagFixturesTest {

	private static final Path FIXTURES = Path.of("src/test/resources/stream-flag-fixtures");
	private static final Path PYTHON_FIXTURES = Path.of("../backend/activities/tests/fixtures/stream_flags");
	private static final ObjectMapper MAPPER = JsonMapper.builder().build();

	static Stream<Path> fixtures() throws IOException {
		try (Stream<Path> files = Files.list(FIXTURES)) {
			return files.filter(p -> p.toString().endsWith(".json")).sorted().toList().stream();
		}
	}

	private static Map<Integer, Integer> series(JsonNode node) {
		Map<Integer, Integer> series = new HashMap<>();
		if (node == null) {
			return series;
		}
		for (int t = 0; t < node.size(); t++) {
			if (!node.get(t).isNull()) {
				series.put(t, node.get(t).asInt());
			}
		}
		return series;
	}

	private static Map<String, Object> segment(int startT, int endT) {
		Map<String, Object> segment = new LinkedHashMap<>();
		segment.put("start_t", startT);
		segment.put("end_t", endT);
		return segment;
	}

	private static List<Map<String, Object>> run(JsonNode fixture) {
		JsonNode s = fixture.get("series");
		Map<Integer, Integer> hr = series(s.get("hr"));
		Map<Integer, Integer> cadence = series(s.get("cadence"));
		Map<Integer, Integer> power = series(s.get("power"));
		List<Map<String, Object>> out = new ArrayList<>();
		switch (fixture.get("detector").asString()) {
			case "cadence_lock" -> {
				for (CadenceLockDetector.LockRun r : CadenceLockDetector.detectCadenceLock(hr, cadence)) {
					Map<String, Object> segment = segment(r.startT(), r.endT());
					segment.put("multiplier", r.multiplier());
					out.add(segment);
				}
			}
			case "hr_model" -> {
				// Seconds the other detectors flagged, which the service keeps out of the fit.
				Set<Integer> exclude = new HashSet<>();
				for (JsonNode range : fixture.path("exclude")) {
					for (int t = range.get(0).asInt(); t <= range.get(1).asInt(); t++) {
						exclude.add(t);
					}
				}
				HrPowerModel.Model model = HrPowerModel.fitActivity(hr, power, exclude, HrPowerModel.DEFAULT_TAU_S,
						HrPowerModel.DEFAULT_RESIDUAL_BPM);
				assertThat(HrPowerModel.isTrustworthy(model, HrPowerModel.DEFAULT_RESIDUAL_BPM)).as("%s", model).isTrue();
				for (HrPowerModel.ResidualRun r : HrPowerModel.detectModelResiduals(hr, power, model,
						HrPowerModel.DEFAULT_RESIDUAL_BPM, HrPowerModel.DEFAULT_MIN_DURATION_S,
						HrPowerModel.DEFAULT_MAX_GAP_S)) {
					out.add(segment(r.startT(), r.endT()));
				}
			}
			case "spike" -> {
				String field = fixture.get("field").asString();
				Map<Integer, Integer> primary = field.equals("heartrate") ? hr : power;
				Map<Integer, Integer> gracePower = field.equals("heartrate") && !power.isEmpty() ? power : null;
				JsonNode threshold = fixture.get("threshold_power");
				Double thresholdPower = threshold == null || threshold.isNull() ? null : threshold.asDouble();
				for (SpikeDetector.SpikeRun r : SpikeDetector.detectSpikes(primary, field, gracePower, thresholdPower)) {
					out.add(segment(r.startT(), r.endT()));
				}
			}
			default -> throw new AssertionError("unknown detector " + fixture.get("detector"));
		}
		return out;
	}

	@Test
	void fixturesExist() throws IOException {
		assertThat(fixtures()).isNotEmpty();
	}

	@ParameterizedTest(name = "{0}")
	@MethodSource("fixtures")
	void detectorMatchesFixture(Path path) throws IOException {
		JsonNode fixture = MAPPER.readTree(path.toFile());
		List<Map<String, Object>> expected = MAPPER.convertValue(fixture.get("expected"),
				MAPPER.getTypeFactory().constructCollectionType(List.class, Map.class));

		assertThat(run(fixture)).as(fixture.get("description").asString()).isEqualTo(expected);
	}

	@ParameterizedTest(name = "{0}")
	@MethodSource("fixtures")
	void fixtureIsIdenticalToThePythonCopy(Path path) throws IOException {
		if (!Files.isDirectory(PYTHON_FIXTURES)) {
			return; // backend/ not checked out alongside
		}
		Path python = PYTHON_FIXTURES.resolve(path.getFileName());
		assertThat(Files.readAllBytes(path)).isEqualTo(Files.readAllBytes(python));
	}
}
