package com.cadence.api.security.oauth;

import com.cadence.api.common.config.CadenceProperties;
import java.time.Duration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.security.oauth2.core.AuthorizationGrantType;
import org.springframework.security.oauth2.core.ClientAuthenticationMethod;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClient;
import org.springframework.security.oauth2.server.authorization.settings.ClientSettings;
import org.springframework.security.oauth2.server.authorization.settings.OAuth2TokenFormat;
import org.springframework.security.oauth2.server.authorization.settings.TokenSettings;

/**
 * The OAuth client for the MCP server, used by Claude.ai/Claude Desktop's remote-connector
 * flow - a genuine third-party grant, unlike {@link FirstPartyClientConfig}'s trusted first-party
 * client, so this one requires PKCE and a real consent screen. The redirect URI is Anthropic's
 * documented constant for hosted Claude surfaces (web/Desktop/mobile/Cowork), not derived from
 * CORS config like the first-party client's - Claude is never same-origin with this API.
 *
 * <p>No Dynamic Client Registration endpoint exists or is needed: per Anthropic's own docs
 * (claude.com/docs/connectors/building/authentication), a user adding this as a custom connector
 * pastes this client's id/secret into Claude's "Add custom connector -&gt; Advanced settings"
 * alongside the server URL - a fully self-service path with no registration_endpoint required.
 *
 * <p>{@code coach} is deliberately excluded from this client's scopes for now - whether an AI
 * assistant should be able to act on a coach's behalf against a shared athlete's data is a real
 * product question, left for a later phase.
 *
 * <p>Each AI coach also gets a client of its own ({@link #coachClient}), with the same protections.
 * That is how ChatGPT connects; it only uses the fixed redirect URI below with servers that
 * implement RFC 9207 - see {@link IssuerIdentifyingResponseHandler}.
 */
@Configuration
public class McpClientConfig {

	public static final String CLIENT_ID = "cadence-mcp";

	/** Claude's documented OAuth callback for hosted surfaces - not environment-specific. */
	private static final String CLAUDE_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback";

	/** ChatGPT's documented stable OAuth callback for servers that return {@code iss}. */
	private static final String CHATGPT_REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect";

	/** The only account allowed to authorize a coach's client - see {@link CoachClientAuthenticationProvider}. */
	static final String COACH_EMAIL_SETTING = "cadence.coach-email";

	@Bean
	public RegisteredClient cadenceMcpClient(PasswordEncoder passwordEncoder, CadenceProperties properties) {
		return assistantClient(CLIENT_ID, passwordEncoder.encode(properties.oauth().mcpClientSecret()), clientSettings().build())
				.redirectUri(CLAUDE_REDIRECT_URI)
				.build();
	}

	static RegisteredClient coachClient(OAuthClient client) {
		ClientSettings settings = clientSettings().setting(COACH_EMAIL_SETTING, client.getCoach().getEmail()).build();
		return assistantClient(client.getClientId(), client.getClientSecretHash(), settings)
				.redirectUri(CHATGPT_REDIRECT_URI)
				.redirectUri(CLAUDE_REDIRECT_URI)
				.build();
	}

	private static ClientSettings.Builder clientSettings() {
		return ClientSettings.builder().requireProofKey(true).requireAuthorizationConsent(true);
	}

	private static RegisteredClient.Builder assistantClient(String clientId, String encodedSecret, ClientSettings settings) {
		return RegisteredClient.withId(clientId)
				.clientId(clientId)
				.clientSecret(encodedSecret)
				.clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_BASIC)
				.clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_POST)
				.authorizationGrantType(AuthorizationGrantType.AUTHORIZATION_CODE)
				.authorizationGrantType(AuthorizationGrantType.REFRESH_TOKEN)
				.scope("activities:read")
				.scope("activities:write")
				.scope("workouts:write")
				.scope("calendar:write")
				.scope("gear:write")
				// Not a real Cadence permission - Claude auto-appends this to the authorization
				// request when the AS metadata advertises it in scopes_supported (see
				// SecurityConfig's protectedResourceMetadata customizer) to obtain a refresh
				// token. Found live: without registering it here too, Spring Authorization
				// Server rejects the whole request as invalid_scope before login is even reached.
				.scope("offline_access")
				.clientSettings(settings)
				.tokenSettings(TokenSettings.builder()
						.accessTokenFormat(OAuth2TokenFormat.REFERENCE)
						.accessTokenTimeToLive(Duration.ofSeconds(21600))
						.refreshTokenTimeToLive(Duration.ofDays(30))
						.reuseRefreshTokens(false)
						.build());
	}
}
