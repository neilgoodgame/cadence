package com.cadence.api.security;

import java.util.List;
import java.util.Optional;
import java.util.Set;

/**
 * Issue #619: which OAuth scopes a REST request needs. This is the one central rule. Each
 * controller still makes its own per-athlete {@link AccessGuard} check; this decides what the
 * token itself may do, which is what a user consents to when connecting a client or minting a
 * personal access token.
 *
 * <ul>
 * <li><b>Writes</b> need their resource group's write scope: see {@link #WRITE_GROUPS}. Anything
 * under {@code /v1/} not listed there is athlete/activity data, group {@code activities:write}.</li>
 * <li><b>Reads</b> (GET, HEAD, and the few operations in {@link #READ_SCOPED_OPERATIONS}) accept {@code activities:read} - the umbrella "read my training data" scope MCP
 * read tools also use - <i>or</i> the group's own write scope. The repo's own scripts mint a
 * {@code workouts:write}- or {@code gear:write}-only token and read before they write, and a
 * scope that may change a group can't reasonably be refused a look at it. The read-scoped
 * operations are POSTs that only compute and return, plus activity comments, which openapi.yaml
 * documents as read-gated so a viewer can comment.</li>
 * <li><b>OPTIONS</b> needs no scope: it reveals only the allowed methods. Spring answers it without
 * reaching the controller, so treating it as unscoped keeps the two backends in step.</li>
 * <li><b>Roster</b> ({@code /v1/shares}, {@code /v1/coach}) needs {@code coach} for every
 * method.</li>
 * <li><b>Unscoped</b> ({@link #UNSCOPED_PREFIXES}): identity, token minting (which runs its own
 * subset-of-caller check), admin (gated by the admin flag) and public routes - and everything
 * outside {@code /v1/}, including {@code /mcp}, whose tools check scopes themselves.</li>
 * </ul>
 *
 * <p>Mirrors Django's {@code core.scope_policy}; keep the two tables identical.
 */
public final class RestScopePolicy {

	public static final String ACTIVITIES_READ = "activities:read";
	public static final String ACTIVITIES_WRITE = "activities:write";
	public static final String WORKOUTS_WRITE = "workouts:write";
	public static final String CALENDAR_WRITE = "calendar:write";
	public static final String GEAR_WRITE = "gear:write";
	public static final String COACH = "coach";

	private static final Set<String> SAFE_METHODS = Set.of("GET", "HEAD");

	/** Prefixes that need no scope beyond being authenticated (or are public). */
	static final List<String> UNSCOPED_PREFIXES = List.of("/v1/me", "/v1/auth", "/v1/admin", "/v1/public");

	/** Prefixes whose every method needs {@code coach}. */
	static final List<String> COACH_PREFIXES = List.of("/v1/shares", "/v1/coach");

	/** Non-GET operations that read scope satisfies (each handler checks read access only).
	 * {@code *} is one path segment. */
	static final List<Operation> READ_SCOPED_OPERATIONS = List.of(
			new Operation("POST", "/v1/activities/*/splits"),
			new Operation("POST", "/v1/races/*/splits"),
			new Operation("POST", "/v1/activities/*/streams/repair-proposal"),
			new Operation("POST", "/v1/activities/*/comments"),
			new Operation("DELETE", "/v1/activities/*/comments/*"));

	record Operation(String method, String pattern) {
	}

	/** Write scope by prefix, most specific first; unlisted /v1/ paths fall to activities:write. */
	static final List<Group> WRITE_GROUPS = List.of(
			new Group("/v1/garmin/workout-ops", WORKOUTS_WRITE),
			new Group("/v1/garmin/workout-links", WORKOUTS_WRITE),
			new Group("/v1/workouts", WORKOUTS_WRITE),
			new Group("/v1/workout-folders", WORKOUTS_WRITE),
			new Group("/v1/scheduled-workouts", CALENDAR_WRITE),
			new Group("/v1/gear", GEAR_WRITE));

	record Group(String prefix, String writeScope) {
	}

	/** Satisfied by holding any one of {@code anyOf}. */
	public record Requirement(List<String> anyOf) {

		public boolean isMetBy(Set<String> scopes) {
			return anyOf.stream().anyMatch(scopes::contains);
		}

		public String describe() {
			return "'" + String.join("' or '", anyOf) + "' scope";
		}
	}

	private RestScopePolicy() {
	}

	/** What this request needs, or empty when it needs no scope. */
	public static Optional<Requirement> requirement(String method, String path) {
		String verb = method.toUpperCase();
		if (verb.equals("OPTIONS") || !path.startsWith("/v1/") || matchesAny(path, UNSCOPED_PREFIXES)) {
			return Optional.empty();
		}
		if (matchesAny(path, COACH_PREFIXES)) {
			return Optional.of(new Requirement(List.of(COACH)));
		}
		String groupWrite = groupWriteScope(path);
		boolean read = SAFE_METHODS.contains(verb) || READ_SCOPED_OPERATIONS.stream()
				.anyMatch(op -> op.method().equals(verb) && segmentsMatch(path, op.pattern()));
		return Optional.of(new Requirement(read ? List.of(ACTIVITIES_READ, groupWrite) : List.of(groupWrite)));
	}

	private static String groupWriteScope(String path) {
		for (Group group : WRITE_GROUPS) {
			if (matches(path, group.prefix())) {
				return group.writeScope();
			}
		}
		return ACTIVITIES_WRITE;
	}

	private static boolean matchesAny(String path, List<String> prefixes) {
		return prefixes.stream().anyMatch(prefix -> matches(path, prefix));
	}

	/** Segment-aware: {@code /v1/workouts} matches {@code /v1/workouts/x}, not {@code /v1/workouts-x}. */
	private static boolean matches(String path, String prefix) {
		return path.equals(prefix) || path.startsWith(prefix + "/");
	}

	private static boolean segmentsMatch(String path, String pattern) {
		String[] actual = path.split("/");
		String[] expected = pattern.split("/");
		if (actual.length != expected.length) {
			return false;
		}
		for (int i = 0; i < actual.length; i++) {
			if (!expected[i].equals("*") && !expected[i].equals(actual[i])) {
				return false;
			}
		}
		return true;
	}
}
