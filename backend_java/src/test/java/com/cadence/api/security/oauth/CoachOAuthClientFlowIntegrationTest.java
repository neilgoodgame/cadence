package com.cadence.api.security.oauth;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.anonymous;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.httpBasic;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.user;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.redirectedUrl;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.common.config.CadenceProperties;
import com.cadence.api.security.AuthContext;
import com.cadence.api.security.AuthContextHolder;
import com.cadence.api.sharing.SharingService;
import com.cadence.api.sharing.dto.CreateVirtualCoachRequest;
import com.cadence.api.sharing.dto.VirtualCoachCreatedResponse;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import com.cadence.api.workouts.Workout;
import com.cadence.api.workouts.WorkoutRepository;
import com.jayway.jsonpath.JsonPath;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.util.MultiValueMap;
import org.springframework.web.util.UriComponentsBuilder;
import org.springframework.web.util.UriUtils;

/**
 * The authorization-code flow as ChatGPT runs it (predefined client, PKCE, {@code resource}
 * parameter), against the client created with an AI coach. ChatGPT rejects any authorization
 * response, success or error, whose {@code iss} isn't exactly the metadata's issuer.
 */
@AutoConfigureMockMvc
class CoachOAuthClientFlowIntegrationTest extends IntegrationTest {

	private static final String REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect";
	private static final String VERIFIER = "chatgpt-flow-verifier-0123456789-0123456789-0123456789";
	private static final String STATE = "st&te +/=1";

	@Autowired
	private MockMvc mockMvc;

	@Autowired
	private CadenceProperties properties;

	@Autowired
	private SharingService sharingService;

	@Autowired
	private UserRepository userRepository;

	@Autowired
	private WorkoutRepository workoutRepository;

	private User athlete;
	private VirtualCoachCreatedResponse coach;

	/** A new coach per test: an approval is remembered, which would skip the next consent page. */
	@BeforeEach
	void createCoach() {
		athlete = new User();
		athlete.setEmail("coach-oauth-flow-" + UUID.randomUUID() + "@example.cc");
		athlete.setName("Athlete");
		athlete.setPassword("irrelevant-for-this-test");
		userRepository.save(athlete);
		AuthContextHolder.set(AuthContext.self(athlete.getId(), Set.of(), AuthContext.CredentialKind.OAUTH2));
		try {
			coach = sharingService.createVirtualCoach(athlete,
					new CreateVirtualCoachRequest("ChatGPT", List.of("activities:read")));
		}
		finally {
			AuthContextHolder.clear();
		}
	}

	private MockHttpServletRequestBuilder authorize(String scope, String redirectUri, String principal) throws Exception {
		String challenge = Base64.getUrlEncoder().withoutPadding().encodeToString(
				MessageDigest.getInstance("SHA-256").digest(VERIFIER.getBytes(StandardCharsets.US_ASCII)));
		return get("/oauth/authorize")
				.queryParam("response_type", "code")
				.queryParam("client_id", coach.oauthClient().clientId())
				.queryParam("redirect_uri", redirectUri)
				.queryParam("scope", scope)
				.queryParam("state", STATE)
				.queryParam("code_challenge", challenge)
				.queryParam("code_challenge_method", "S256")
				.queryParam("resource", properties.oauth().issuer() + "/mcp")
				.accept(MediaType.TEXT_HTML)
				.with(user(principal));
	}

	private String consentState() throws Exception {
		String html = mockMvc.perform(authorize("activities:read offline_access", REDIRECT_URI, coach.email()))
				.andExpect(status().isOk()).andReturn().getResponse().getContentAsString();
		Matcher matcher = Pattern.compile("name=\"state\" value=\"([^\"]+)\"").matcher(html);
		assertThat(matcher.find()).isTrue();
		return matcher.group(1);
	}

	private MultiValueMap<String, String> callback(MockHttpServletRequestBuilder request) throws Exception {
		String location = mockMvc.perform(request).andExpect(status().is3xxRedirection())
				.andReturn().getResponse().getRedirectedUrl();
		assertThat(location).startsWith(REDIRECT_URI + "?");
		MultiValueMap<String, String> params = UriComponentsBuilder.fromUriString(location).build().getQueryParams();
		assertThat(decoded(params, "iss")).isEqualTo(properties.oauth().issuer());
		assertThat(decoded(params, "state")).isEqualTo(STATE);
		return params;
	}

	private static String decoded(MultiValueMap<String, String> params, String name) {
		return UriUtils.decode(params.getFirst(name), StandardCharsets.UTF_8);
	}

	private ResultActions exchange(String code) throws Exception {
		return mockMvc.perform(post("/oauth/token")
				.with(httpBasic(coach.oauthClient().clientId(), coach.oauthClient().clientSecret()))
				.param("grant_type", "authorization_code")
				.param("code", code)
				.param("redirect_uri", REDIRECT_URI)
				.param("code_verifier", VERIFIER)
				.param("resource", properties.oauth().issuer() + "/mcp"));
	}

	private String approve() throws Exception {
		return decoded(callback(post("/oauth/authorize")
				.param("client_id", coach.oauthClient().clientId())
				.param("state", consentState())
				.param("scope", "activities:read", "offline_access")
				.with(user(coach.email()))), "code");
	}

	private ResultActions refresh(String refreshToken) throws Exception {
		return mockMvc.perform(post("/oauth/token")
				.with(httpBasic(coach.oauthClient().clientId(), coach.oauthClient().clientSecret()))
				.param("grant_type", "refresh_token")
				.param("refresh_token", refreshToken));
	}

	@Test
	void approvingConnectsToTheAthleteUntilTheCoachIsRemoved() throws Exception {
		Workout workout = new Workout();
		workout.setCreatedBy(athlete);
		workout.setName("Coach OAuth flow ride");
		workout.setSport(Sport.BIKE);
		workoutRepository.save(workout);

		String first = exchange(approve()).andExpect(status().isOk()).andReturn().getResponse().getContentAsString();
		String tokens = refresh(JsonPath.read(first, "$.refresh_token"))
				.andExpect(status().isOk()).andReturn().getResponse().getContentAsString();
		String bearer = "Bearer " + JsonPath.read(tokens, "$.access_token");
		mockMvc.perform(get("/v1/workouts").header("Authorization", bearer))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.data[0].id").value(workout.getId()));

		sharingService.deleteShare(coach.share().id());

		mockMvc.perform(get("/v1/workouts").header("Authorization", bearer)).andExpect(status().isUnauthorized());
		refresh(JsonPath.read(tokens, "$.refresh_token")).andExpect(status().isUnauthorized());
	}

	@Test
	void anyoneButTheCoachIsRefused() throws Exception {
		MultiValueMap<String, String> params = callback(authorize("activities:read", REDIRECT_URI, athlete.getEmail()));
		assertThat(params.getFirst("error")).isEqualTo("access_denied");
		assertThat(params).doesNotContainKey("code");
	}

	@Test
	void aSignedOutVisitorIsSentToLogIn() throws Exception {
		mockMvc.perform(authorize("activities:read", REDIRECT_URI, coach.email()).with(anonymous()))
				.andExpect(status().is3xxRedirection())
				.andExpect(redirectedUrl("/login"));
	}

	@Test
	void denyingConsentStillIdentifiesTheIssuer() throws Exception {
		MultiValueMap<String, String> params = callback(post("/oauth/authorize")
				.param("client_id", coach.oauthClient().clientId())
				.param("state", consentState())
				.with(user(coach.email())));
		assertThat(params.getFirst("error")).isEqualTo("access_denied");
	}

	@Test
	void anInvalidScopeErrorStillIdentifiesTheIssuer() throws Exception {
		assertThat(callback(authorize("coach", REDIRECT_URI, coach.email())).getFirst("error")).isEqualTo("invalid_scope");
	}

	@Test
	void anUnregisteredRedirectUriIsNeverRedirectedTo() throws Exception {
		mockMvc.perform(authorize("activities:read", "https://chatgpt.com.evil.example/callback", coach.email()))
				.andExpect(status().isBadRequest());
	}
}
