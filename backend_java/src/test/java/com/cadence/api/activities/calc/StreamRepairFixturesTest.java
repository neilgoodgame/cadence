package com.cadence.api.activities.calc;

import static org.assertj.core.api.Assertions.assertThat;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.json.JsonMapper;

/**
 * Issue #636 (part 2): runs {@link StreamRepair#propose} over the shared JSON fixtures -
 * stream-repair-fixtures/ is a byte-identical copy of backend's
 * activities/tests/fixtures/stream_repair/ (written by its generate.py), so both backends are held
 * to identical inputs and output, including the rounding of exact halves. A failure after a
 * deliberate change to either implementation means porting the change to the other - never editing
 * a fixture's expected value by hand.
 */
class StreamRepairFixturesTest {

	private static final Path FIXTURES = Path.of("src/test/resources/stream-repair-fixtures");
	private static final Path PYTHON_FIXTURES = Path.of("../backend/activities/tests/fixtures/stream_repair");
	private static final ObjectMapper MAPPER = JsonMapper.builder().build();

	static Stream<Path> fixtures() throws IOException {
		try (Stream<Path> files = Files.list(FIXTURES)) {
			return files.filter(p -> p.toString().endsWith(".json")).sorted().toList().stream();
		}
	}

	private static Map<Integer, Integer> series(JsonNode node) {
		Map<Integer, Integer> series = new HashMap<>();
		if (node == null || node.isNull()) {
			return series;
		}
		for (int t = 0; t < node.size(); t++) {
			if (!node.get(t).isNull()) {
				series.put(t, node.get(t).asInt());
			}
		}
		return series;
	}

	private static Double nullableDouble(JsonNode node) {
		return node == null || node.isNull() ? null : node.asDouble();
	}

	@Test
	void fixturesExist() throws IOException {
		assertThat(fixtures()).isNotEmpty();
	}

	@ParameterizedTest(name = "{0}")
	@MethodSource("fixtures")
	void proposeMatchesFixture(Path path) throws IOException {
		JsonNode fixture = MAPPER.readTree(path.toFile());
		Map<Integer, Integer> power = series(fixture.get("power"));
		JsonNode m = fixture.get("model");
		HrPowerModel.Model model = m == null || m.isNull() ? null
				: new HrPowerModel.Model(m.get("a").asDouble(), m.get("b").asDouble(), m.get("c").asDouble(),
						m.get("tau_s").asInt(), m.get("r2").asDouble(), m.get("rmse_bpm").asDouble(),
						m.get("n_samples").asInt(), m.get("fit_source").asString());
		List<StreamRepair.Segment> segments = new ArrayList<>();
		for (JsonNode s : fixture.get("segments")) {
			segments.add(new StreamRepair.Segment(s.get(0).asInt(), s.get(1).asInt()));
		}

		List<StreamRepair.SegmentProposal> actual = StreamRepair.propose(series(fixture.get("series")),
				power.isEmpty() ? null : power, segments, model, fixture.get("method").asString(),
				fixture.get("interpolate_max_s").asInt(), fixture.get("low").asInt(), fixture.get("high").asInt());

		JsonNode expected = fixture.get("expected");
		assertThat(actual).as(fixture.get("description").asString()).hasSize(expected.size());
		for (int i = 0; i < actual.size(); i++) {
			StreamRepair.SegmentProposal a = actual.get(i);
			JsonNode e = expected.get(i);
			assertThat(a.startT()).isEqualTo(e.get("start_t").asInt());
			assertThat(a.endT()).isEqualTo(e.get("end_t").asInt());
			assertThat(a.methodUsed()).isEqualTo(e.get("method_used").asString());
			assertThat(a.fallback()).isEqualTo(e.get("fallback").isNull() ? null : e.get("fallback").asString());
			assertThat(a.anchors().left()).isEqualTo(nullableDouble(e.get("anchors").get("left")));
			assertThat(a.anchors().right()).isEqualTo(nullableDouble(e.get("anchors").get("right")));
			List<Integer> proposed = new ArrayList<>();
			e.get("proposed").forEach(v -> proposed.add(v.asInt()));
			assertThat(a.proposed()).isEqualTo(proposed);
			assertThat(a.stats().meanDelta()).isEqualTo(nullableDouble(e.get("mean_delta")));
			assertThat(a.stats().maxAbsDelta())
					.isEqualTo(e.get("max_abs_delta").isNull() ? null : e.get("max_abs_delta").asInt());
		}
	}

	@ParameterizedTest(name = "{0}")
	@MethodSource("fixtures")
	void fixtureIsIdenticalToThePythonCopy(Path path) throws IOException {
		if (!Files.isDirectory(PYTHON_FIXTURES)) {
			return; // backend/ not checked out alongside
		}
		assertThat(Files.readAllBytes(path)).isEqualTo(Files.readAllBytes(PYTHON_FIXTURES.resolve(path.getFileName())));
	}
}
