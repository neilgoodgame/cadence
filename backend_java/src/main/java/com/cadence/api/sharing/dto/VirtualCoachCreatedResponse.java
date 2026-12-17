package com.cadence.api.sharing.dto;

import com.cadence.api.tokens.dto.AccessTokenCreatedResponse;

/** {@code password}, {@code token.secret} and {@code oauthClient.clientSecret} are all shown once
 * and never retrievable again - {@code email}+{@code password} log the coach into Cadence itself
 * (e.g. completing an MCP client's OAuth authorization as it), {@code oauthClient} is the client
 * to enter in an MCP client that signs in over OAuth (ChatGPT, Claude), {@code token} is a
 * delegated personal access token for clients that accept a bearer token directly instead. */
public record VirtualCoachCreatedResponse(ShareResponse share, String email, String password,
		AccessTokenCreatedResponse token, OAuthClientCredentials oauthClient) {

	public record OAuthClientCredentials(String clientId, String clientSecret) {
	}
}
