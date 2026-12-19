package com.cadence.api.security;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.List;
import java.util.Optional;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;

/** Issue #619: the scope table itself. Django's test_scope_policy.py asserts the same rows. */
class RestScopePolicyTest {

	@ParameterizedTest(name = "{0} {1} -> {2}")
	@CsvSource({
			// reads: the umbrella read scope, or the group's own write scope
			"GET, /v1/activities, activities:read|activities:write",
			"GET, /v1/gear/bikes, activities:read|gear:write",
			"GET, /v1/workouts/wkt_1, activities:read|workouts:write",
			"GET, /v1/garmin/workout-links, activities:read|workouts:write",
			"GET, /v1/scheduled-workouts, activities:read|calendar:write",
			"HEAD, /v1/calendar, activities:read|activities:write",
			// POSTs that only compute, and activity comments (read-gated), are reads
			"POST, /v1/activities/act_1/splits, activities:read|activities:write",
			"POST, /v1/races/rac_1/splits, activities:read|activities:write",
			"POST, /v1/activities/act_1/streams/repair-proposal, activities:read|activities:write",
			"POST, /v1/activities/act_1/comments, activities:read|activities:write",
			"DELETE, /v1/activities/act_1/comments/cmt_1, activities:read|activities:write",
			// writes by group
			"POST, /v1/activities, activities:write",
			"POST, /v1/activities/act_1/streams/patch, activities:write",
			"PATCH, /v1/athletes/usr_1, activities:write",
			"POST, /v1/athletes/usr_1/threshold-exclusions, activities:write",
			"PUT, /v1/garmin/connection, activities:write",
			"POST, /v1/webhooks, activities:write",
			"POST, /v1/export, activities:write",
			"DELETE, /v1/tags/tag_1, activities:write",
			"POST, /v1/workouts, workouts:write",
			"POST, /v1/workout-folders, workouts:write",
			"POST, /v1/garmin/workout-ops, workouts:write",
			"POST, /v1/scheduled-workouts, calendar:write",
			"PATCH, /v1/gear/shoes/sho_1, gear:write",
			"POST, /v1/gear/shoe-catalog, gear:write",
			// roster: coach for every method
			"GET, /v1/shares, coach",
			"POST, /v1/shares/virtual-coach, coach",
			"GET, /v1/coach/athletes, coach",
			// segment-aware prefixes and patterns
			"POST, /v1/workouts-x, activities:write",
			"POST, /v1/gearbox, activities:write",
			"POST, /v1/activities/act_1/splits/x, activities:write",
			"DELETE, /v1/activities/act_1/comments, activities:write",
			"POST, /v1/races/rac_1/comments, activities:write" })
	void requirement(String method, String path, String anyOf) {
		assertThat(RestScopePolicy.requirement(method, path)).map(RestScopePolicy.Requirement::anyOf)
				.contains(List.of(anyOf.split("\\|")));
	}

	@ParameterizedTest(name = "{0} {1} -> none")
	@CsvSource({ "GET, /v1/me", "GET, /v1/me/contexts", "POST, /v1/auth/tokens", "POST, /v1/auth/jwt",
			"DELETE, /v1/auth/tokens/pat_1", "PATCH, /v1/admin/users/usr_1", "GET, /v1/public/races/rac_1",
			"POST, /mcp", "GET, /healthz", "POST, /oauth/token", "OPTIONS, /v1/activities", "OPTIONS, /v1/shares" })
	void unscoped(String method, String path) {
		assertThat(RestScopePolicy.requirement(method, path)).isEqualTo(Optional.empty());
	}
}
