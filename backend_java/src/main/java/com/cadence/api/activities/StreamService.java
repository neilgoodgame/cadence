package com.cadence.api.activities;

import com.cadence.api.activities.calc.RunningPowerSanitizer;
import com.cadence.api.activities.dto.StreamsResponse;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/** Fill the response arrays directly from a PostgreSQL cursor, without per-sample ORM proxies. */
@Service
public class StreamService {

	private static final Set<String> SCALAR_FIELDS = Set.of(
			"time", "power", "heartrate", "cadence", "altitude", "distance", "speed",
			"air_temp", "humidity", "core_temp", "skin_temp", "heat_strain");

	private final JdbcTemplate jdbc;
	private final UserRepository userRepository;

	public StreamService(JdbcTemplate jdbc, UserRepository userRepository) {
		this.jdbc = jdbc;
		this.userRepository = userRepository;
	}

	@FunctionalInterface
	private interface ChannelReader {
		void append(ResultSet row) throws SQLException;
	}

	// PostgreSQL needs a transaction and positive fetch size to fetch incrementally.
	// Close the cursor before the controller starts writing to the client.
	@Transactional(readOnly = true)
	public StreamsResponse getStreams(Activity activity, String fieldsParam, String resolution) {
		int step = switch (resolution) {
			case "medium" -> 5;
			case "low" -> 15;
			default -> 1;
		};
		boolean defaults = fieldsParam == null || fieldsParam.isBlank();
		Set<String> requested = defaults ? SCALAR_FIELDS : new LinkedHashSet<>(List.of(fieldsParam.split(",")));
		Map<String, Object> buffers = new LinkedHashMap<>();
		List<String> columns = new ArrayList<>();
		List<ChannelReader> readers = new ArrayList<>();

		if (activity.isHasGps() && (defaults || requested.contains("latlng"))) {
			List<List<Double>> fixes = new ArrayList<>();
			buffers.put("latlng", fixes);
			columns.add("lat");
			columns.add("lng");
			readers.add(row -> {
				Double lat = (Double) row.getObject(1);
				Double lng = (Double) row.getObject(2);
				if (lat != null && lng != null) {
					fixes.add(List.of(lat, lng));
				}
			});
		}
		for (String field : requested) {
			// Only allowlisted column names may reach SQL.
			if (!SCALAR_FIELDS.contains(field)) {
				continue;
			}
			columns.add(switch (field) {
				case "time" -> "t";
				case "distance" -> "distance_km";
				default -> field;
			});
			int index = columns.size();
			List<Object> values = new ArrayList<>();
			buffers.put(field, values);
			if (field.equals("power") && activity.getSport() == Sport.RUN) {
				int ceiling = userRepository.findById(activity.getAthlete().getId())
						.map(User::getMaxRunningPowerWatts).orElse(1000);
				readers.add(row -> values.add(RunningPowerSanitizer.sanitizeOne(
						(Integer) row.getObject(index), Sport.RUN, ceiling)));
			} else {
				readers.add(row -> values.add(row.getObject(index)));
			}
		}
		if (!columns.isEmpty()) {
			readSamples(activity.getId(), step, columns, readers.toArray(ChannelReader[]::new));
		}
		return new StreamsResponse(resolution, buffers);
	}

	private void readSamples(String id, int step, List<String> columns, ChannelReader[] readers) {
		// Anchor decimation to the first recorded second, including when t starts above zero.
		String sql = "select " + String.join(", ", columns) + " from record where activity_id = ?"
				+ (step == 1 ? "" : " and mod(t - (select min(t) from record where activity_id = ?), ?) = 0")
				+ " order by t";
		jdbc.query(sql, statement -> {
			statement.setFetchSize(200);
			statement.setString(1, id);
			if (step > 1) {
				statement.setString(2, id);
				statement.setInt(3, step);
			}
		}, row -> {
			for (ChannelReader reader : readers) {
				reader.append(row);
			}
		});
	}
}
