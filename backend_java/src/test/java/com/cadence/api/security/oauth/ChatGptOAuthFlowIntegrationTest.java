package com.cadence.api.security.oauth;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.httpBasic;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.user;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.common.config.CadenceProperties;
import com.cadence.api.support.IntegrationTest;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.util.MultiValueMap;
import org.springframework.web.util.UriComponentsBuilder;
import org.springframework.web.util.UriUtils;

/**
 * The authorization-code flow as ChatGPT runs it (predefined client, PKCE, {@code resource}
 * parameter). ChatGPT rejects any authorization response, success or error, whose {@code iss}
 * isn't exactly the metadata's issuer.
 */
@AutoConfigureMockMvc
class ChatGptOAuthFlowIntegrationTest extends IntegrationTest {

	private static final String REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect";
	private static final String VERIFIER = "chatgpt-flow-verifier-0123456789-0123456789-0123456789";
	private static final String STATE = "st&te +/=1";
	/** One user per outcome: an approval is remembered, so a shared one would skip the consent page. */
	private static final String APPROVER = "chatgpt-flow-approver@example.cc";
	private static final String DENIER = "chatgpt-flow-denier@example.cc";

	@Autowired
	private MockMvc mockMvc;

	@Autowired
	private CadenceProperties properties;

	private MockHttpServletRequestBuilder authorize(String scope, String redirectUri, String principal) throws Exception {
		String challenge = Base64.getUrlEncoder().withoutPadding().encodeToString(
				MessageDigest.getInstance("SHA-256").digest(VERIFIER.getBytes(StandardCharsets.US_ASCII)));
		return get("/oauth/authorize")
				.queryParam("response_type", "code")
				.queryParam("client_id", McpClientConfig.CHATGPT_CLIENT_ID)
				.queryParam("redirect_uri", redirectUri)
				.queryParam("scope", scope)
				.queryParam("state", STATE)
				.queryParam("code_challenge", challenge)
				.queryParam("code_challenge_method", "S256")
				.queryParam("resource", properties.oauth().issuer() + "/mcp")
				.accept(MediaType.TEXT_HTML)
				.with(user(principal));
	}

	private String consentState(String principal) throws Exception {
		String html = mockMvc.perform(authorize("activities:read offline_access", REDIRECT_URI, principal))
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

	@Test
	void approvingIssuesACodeThatExchangesForARefreshableToken() throws Exception {
		MultiValueMap<String, String> params = callback(post("/oauth/authorize")
				.param("client_id", McpClientConfig.CHATGPT_CLIENT_ID)
				.param("state", consentState(APPROVER))
				.param("scope", "activities:read", "offline_access")
				.with(user(APPROVER)));

		mockMvc.perform(post("/oauth/token")
						.with(httpBasic(McpClientConfig.CHATGPT_CLIENT_ID, "chatgpt-test-secret"))
						.param("grant_type", "authorization_code")
						.param("code", decoded(params, "code"))
						.param("redirect_uri", REDIRECT_URI)
						.param("code_verifier", VERIFIER)
						.param("resource", properties.oauth().issuer() + "/mcp"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.access_token").exists())
				.andExpect(jsonPath("$.refresh_token").exists());
	}

	@Test
	void denyingConsentStillIdentifiesTheIssuer() throws Exception {
		MultiValueMap<String, String> params = callback(post("/oauth/authorize")
				.param("client_id", McpClientConfig.CHATGPT_CLIENT_ID)
				.param("state", consentState(DENIER))
				.with(user(DENIER)));
		assertThat(params.getFirst("error")).isEqualTo("access_denied");
	}

	@Test
	void anInvalidScopeErrorStillIdentifiesTheIssuer() throws Exception {
		assertThat(callback(authorize("coach", REDIRECT_URI, DENIER)).getFirst("error")).isEqualTo("invalid_scope");
	}

	@Test
	void anUnregisteredRedirectUriIsNeverRedirectedTo() throws Exception {
		mockMvc.perform(authorize("activities:read", "https://chatgpt.com.evil.example/callback", DENIER))
				.andExpect(status().isBadRequest());
	}
}
