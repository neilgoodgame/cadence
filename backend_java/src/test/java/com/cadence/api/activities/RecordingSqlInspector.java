package com.cadence.api.activities;

import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;
import org.hibernate.resource.jdbc.spi.StatementInspector;

/** Test-only recorder: captures every SQL string Hibernate prepares, so a test can assert on the
 * SHAPE of the statement the application actually issued, not just on its result (issue #698:
 * an unpruned 70-partition scan and a pruned one-second scan return identical rows, so only the
 * statement reveals the difference). Only wired up through the test class's own
 * {@code @SpringBootTest(properties = ...)}, mirroring how
 * {@link UnpatchRoundTripIntegrationTest} scopes {@code hibernate.generate_statistics}. */
public class RecordingSqlInspector implements StatementInspector {

	public static final List<String> STATEMENTS = new CopyOnWriteArrayList<>();

	@Override
	public String inspect(String sql) {
		STATEMENTS.add(sql);
		return sql;
	}
}
