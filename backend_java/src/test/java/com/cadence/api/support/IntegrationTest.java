package com.cadence.api.support;

import org.junit.jupiter.api.Tag;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.testcontainers.containers.PostgreSQLContainer;

/**
 * Extend this for any test that needs a real Spring context and/or database - it boots the
 * actual app context against a Testcontainers Postgres instance (same image as
 * {@code docker-compose.yml}) and runs every real migration on startup, including the native
 * partitioning DDL in {@code V10}/{@code V11}, exercising the schema for real rather than
 * mocking JPA.
 *
 * <p>{@code @Tag("integration")} is {@code @Inherited}, so every subclass is tagged without
 * needing its own annotation - same property the Python backend's {@code conftest.py} gets from
 * auto-detecting {@code TestCase}/{@code TransactionTestCase} subclasses: a test needing the
 * database has no way to get one without going through this class, so it can't end up
 * un-tagged by mistake. See {@code build.gradle.kts}'s {@code unitTest}/{@code integrationTest}
 * tasks for how the tag is used to split test runs.
 *
 * <p>Deliberately not {@code @Testcontainers}/{@code @Container}: that pair starts and stops a
 * container per test class, and since this field is {@code static} on a shared base class, two
 * sibling test classes each managing "their" lifecycle on the *same* static container instance
 * race each other - whichever class's tests finish first stops the container out from under any
 * class that runs after it (surfaced as {@code HikariPool - Connection is not available}). This
 * is Testcontainers' own documented "singleton container" pattern instead: start it once, never
 * stop it explicitly, and let the Ryuk reaper container clean it up when the whole JVM/test run
 * ends.
 */
@Tag("integration")
// Throwaway AES-256 key (base64 of 32 ASCII bytes) so Garmin key storage is enabled under test.
// Threshold rebuild jobs run on the committing thread, so a test sees a queued rebuild's effects
// as soon as the call that queued it returns (ThresholdRebuildJobService's Javadoc); tests of
// the background path itself construct the service with inline=false.
@SpringBootTest(properties = {
		"cadence.garmin.encryption-key=MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
		"cadence.threshold-rebuild-jobs.inline=true",
		// Blank by default, which leaves the ChatGPT OAuth client unregistered.
		"cadence.oauth.chatgpt-client-secret=chatgpt-test-secret" })
public abstract class IntegrationTest {

	@ServiceConnection
	static final PostgreSQLContainer<?> POSTGRES = new PostgreSQLContainer<>("postgres:16");

	static {
		POSTGRES.start();
	}
}
