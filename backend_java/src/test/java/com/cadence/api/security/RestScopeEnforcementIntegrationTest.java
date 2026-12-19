package com.cadence.api.security;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.request;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.security.oauth.TokenIssuer;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.HttpMethod;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.web.bind.annotation.RequestMethod;
import org.springframework.web.servlet.mvc.method.RequestMappingInfo;
import org.springframework.web.servlet.mvc.method.annotation.RequestMappingHandlerMapping;

/**
 * Issue #619: a sweep over the real route table. For every REST route that needs a scope, a token
 * holding every scope except that one must get 403 from the scope check - before the handler
 * runs, so placeholder path ids are fine. A new controller is covered automatically; a route the
 * policy forgot can't slip through.
 */
@AutoConfigureMockMvc
class RestScopeEnforcementIntegrationTest extends IntegrationTest {

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;
	@Autowired
	@Qualifier("requestMappingHandlerMapping")
	private RequestMappingHandlerMapping handlerMapping;

	private final Map<String, String> tokenWithout = new HashMap<>();

	private User athlete(String email) {
		return userRepository.findByEmailIgnoreCase(email).orElseGet(() -> {
			User user = new User();
			user.setEmail(email);
			user.setName("Scope sweep");
			user.setPassword("irrelevant-for-this-test");
			return userRepository.save(user);
		});
	}

	private String pat(User user, List<String> scopes) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("scope-sweep-619", scopes, null, null), Set.of()).secret();
	}

	/** A token holding every scope except the ones that would satisfy {@code requirement}. */
	private String tokenWithout(RestScopePolicy.Requirement requirement) {
		return tokenWithout.computeIfAbsent(String.join(",", requirement.anyOf()), key -> {
			List<String> scopes = new ArrayList<>(TokenIssuer.ALL_SCOPES);
			scopes.removeAll(requirement.anyOf());
			return pat(athlete("scope-sweep-619@example.cc"), scopes);
		});
	}

	@Test
	void everyScopedRouteRefusesATokenMissingItsScope() throws Exception {
		List<String> checked = new ArrayList<>();
		List<String> leaks = new ArrayList<>();
		for (RequestMappingInfo info : handlerMapping.getHandlerMethods().keySet()) {
			// A mapping that names no method answers them all, so sweep them all.
			Set<RequestMethod> methods = info.getMethodsCondition().getMethods().isEmpty()
					? Set.of(RequestMethod.GET, RequestMethod.POST, RequestMethod.PUT, RequestMethod.PATCH,
							RequestMethod.DELETE)
					: info.getMethodsCondition().getMethods();
			MediaType consumes = info.getConsumesCondition().getConsumableMediaTypes().stream().findFirst()
					.orElse(MediaType.APPLICATION_JSON);
			for (String pattern : info.getPatternValues()) {
				String path = pattern.replaceAll("\\{[^}]*}", "x0");
				for (RequestMethod method : methods) {
					var requirement = RestScopePolicy.requirement(method.name(), path);
					if (requirement.isEmpty()) {
						continue;
					}
					MockHttpServletRequestBuilder call = request(HttpMethod.valueOf(method.name()), path)
							.header("Authorization", tokenWithout(requirement.get()))
							.contentType(consumes);
					MvcResult result = mockMvc.perform(call).andReturn();
					checked.add(method + " " + pattern);
					if (result.getResponse().getStatus() != 403
							|| !result.getResponse().getContentAsString().contains(requirement.get().describe())) {
						leaks.add(method + " " + pattern + " -> " + result.getResponse().getStatus());
					}
				}
			}
		}
		assertThat(checked).as("routes swept").hasSizeGreaterThan(150);
		assertThat(leaks).as("routes that did not refuse a token missing their scope").isEmpty();
	}

	@Test
	void aReadOnlyTokenReadsButCannotWrite() throws Exception {
		String readOnly = pat(athlete("scope-readonly-619@example.cc"), List.of("activities:read"));
		mockMvc.perform(get("/v1/activities").header("Authorization", readOnly)).andExpect(status().isOk());
		mockMvc.perform(post("/v1/tags").header("Authorization", readOnly).contentType(MediaType.APPLICATION_JSON)
				.content("{\"name\":\"scope-619-tag\"}")).andExpect(status().isForbidden());
	}

	@Test
	void aGroupWriteScopeAlsoReadsItsOwnGroup() throws Exception {
		String workoutsOnly = pat(athlete("scope-workoutsonly-619@example.cc"), List.of("workouts:write"));
		mockMvc.perform(get("/v1/workouts").header("Authorization", workoutsOnly)).andExpect(status().isOk());
		mockMvc.perform(get("/v1/activities").header("Authorization", workoutsOnly)).andExpect(status().isForbidden());
	}

	@Test
	void identityRoutesNeedNoScope() throws Exception {
		String gearOnly = pat(athlete("scope-gearonly-619@example.cc"), List.of("gear:write"));
		mockMvc.perform(get("/v1/me").header("Authorization", gearOnly)).andExpect(status().isOk());
		mockMvc.perform(get("/v1/activities").header("Authorization", gearOnly)).andExpect(status().isForbidden());
	}

	@Test
	void anEmptyScopeTokenCanMintNothing() throws Exception {
		// Review of #702: an empty scope set grants nothing, so it can't widen itself by minting.
		String scopeless = pat(athlete("scope-empty-619@example.cc"), List.of());
		mockMvc.perform(post("/v1/auth/jwt").header("Authorization", scopeless).contentType(MediaType.APPLICATION_JSON)
				.content("{\"scopes\":[\"activities:write\"]}")).andExpect(status().isBadRequest());
		mockMvc.perform(post("/v1/auth/jwt").header("Authorization", scopeless).contentType(MediaType.APPLICATION_JSON)
				.content("{}")).andExpect(status().isBadRequest());
		mockMvc.perform(post("/v1/auth/tokens").header("Authorization", scopeless).contentType(MediaType.APPLICATION_JSON)
				.content("{\"name\":\"wider\",\"scopes\":[\"activities:write\"]}")).andExpect(status().isBadRequest());
	}

	@Test
	void aReadOnlyTokenMayCommentOnAnActivity() throws Exception {
		String readOnly = pat(athlete("scope-comment-619@example.cc"), List.of("activities:read"));
		MvcResult result = mockMvc.perform(post("/v1/activities/act_missing619/comments").header("Authorization", readOnly)
				.contentType(MediaType.APPLICATION_JSON).content("{\"text\":\"hi\"}")).andReturn();
		assertThat(result.getResponse().getStatus()).as("passes the scope check, then 404s on the missing activity")
				.isEqualTo(404);
	}
}
