package com.cadence.api.security.oauth;

import com.cadence.api.common.config.CadenceProperties;
import java.time.Duration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Condition;
import org.springframework.context.annotation.ConditionContext;
import org.springframework.context.annotation.Conditional;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.type.AnnotatedTypeMetadata;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.security.oauth2.core.AuthorizationGrantType;
import org.springframework.security.oauth2.core.ClientAuthenticationMethod;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClient;
import org.springframework.security.oauth2.server.authorization.settings.ClientSettings;
import org.springframework.security.oauth2.server.authorization.settings.OAuth2TokenFormat;
import org.springframework.security.oauth2.server.authorization.settings.TokenSettings;
import org.springframework.util.StringUtils;

/**
 * The OAuth clients for the MCP server: {@code cadence-mcp} for Claude.ai/Claude Desktop and
 * {@code cadence-chatgpt} for ChatGPT. Both are genuine third-party grants, unlike
 * {@link FirstPartyClientConfig}'s trusted first-party client, so they require PKCE and a real
 * consent screen. Each redirect URI is the vendor's documented constant for its hosted surfaces,
 * not derived from CORS config like the first-party client's.
 *
 * <p>The two are separate clients, each with its own secret, so one assistant's access can be
 * rotated or withdrawn without touching the other's. ChatGPT only uses its fixed redirect URI
 * with servers that implement RFC 9207 - see {@link IssuerIdentifyingResponseHandler}.
 *
 * <p>No Dynamic Client Registration endpoint exists or is needed: per Anthropic's own docs
 * (claude.com/docs/connectors/building/authentication), a user adding this as a custom connector
 * pastes this client's id/secret into Claude's "Add custom connector -&gt; Advanced settings"
 * alongside the server URL - a fully self-service path with no registration_endpoint required.
 * ChatGPT likewise accepts a predefined client (developers.openai.com/plugins/build/auth).
 *
 * <p>{@code coach} is deliberately excluded from these clients' scopes for now - whether an AI
 * assistant should be able to act on a coach's behalf against a shared athlete's data is a real
 * product question, left for a later phase.
 */
@Configuration
public class McpClientConfig {

	public static final String CLIENT_ID = "cadence-mcp";

	/** Claude's documented OAuth callback for hosted surfaces - not environment-specific. */
	private static final String CLAUDE_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback";

	public static final String CHATGPT_CLIENT_ID = "cadence-chatgpt";

	/** ChatGPT's documented stable OAuth callback for servers that return {@code iss}. */
	private static final String CHATGPT_REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect";

	@Bean
	public RegisteredClient cadenceMcpClient(PasswordEncoder passwordEncoder, CadenceProperties properties) {
		return assistantClient(CLIENT_ID, passwordEncoder.encode(properties.oauth().mcpClientSecret()), CLAUDE_REDIRECT_URI);
	}

	@Bean
	@Conditional(ChatGptSecretConfigured.class)
	public RegisteredClient cadenceChatGptClient(PasswordEncoder passwordEncoder, CadenceProperties properties) {
		return assistantClient(CHATGPT_CLIENT_ID, passwordEncoder.encode(properties.oauth().chatgptClientSecret()),
				CHATGPT_REDIRECT_URI);
	}

	private static RegisteredClient assistantClient(String clientId, String encodedSecret, String redirectUri) {
		return RegisteredClient.withId(clientId)
				.clientId(clientId)
				.clientSecret(encodedSecret)
				.clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_BASIC)
				.clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_POST)
				.authorizationGrantType(AuthorizationGrantType.AUTHORIZATION_CODE)
				.authorizationGrantType(AuthorizationGrantType.REFRESH_TOKEN)
				.redirectUri(redirectUri)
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
				.clientSettings(ClientSettings.builder()
						.requireProofKey(true)
						.requireAuthorizationConsent(true)
						.build())
				.tokenSettings(TokenSettings.builder()
						.accessTokenFormat(OAuth2TokenFormat.REFERENCE)
						.accessTokenTimeToLive(Duration.ofSeconds(21600))
						.refreshTokenTimeToLive(Duration.ofDays(30))
						.reuseRefreshTokens(false)
						.build())
				.build();
	}

	/** {@code @ConditionalOnProperty} treats a blank value as present, so it can't be used here. */
	static class ChatGptSecretConfigured implements Condition {

		@Override
		public boolean matches(ConditionContext context, AnnotatedTypeMetadata metadata) {
			return StringUtils.hasText(context.getEnvironment().getProperty("cadence.oauth.chatgpt-client-secret"));
		}
	}
}
