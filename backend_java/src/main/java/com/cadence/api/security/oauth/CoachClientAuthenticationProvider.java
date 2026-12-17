package com.cadence.api.security.oauth;

import org.springframework.security.authentication.AnonymousAuthenticationToken;
import org.springframework.security.authentication.AuthenticationProvider;
import org.springframework.security.core.Authentication;
import org.springframework.security.oauth2.core.OAuth2Error;
import org.springframework.security.oauth2.core.OAuth2ErrorCodes;
import org.springframework.security.oauth2.server.authorization.authentication.OAuth2AuthorizationCodeRequestAuthenticationException;
import org.springframework.security.oauth2.server.authorization.authentication.OAuth2AuthorizationCodeRequestAuthenticationToken;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClient;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClientRepository;

/**
 * Only an AI coach itself may authorize its own client. A browser session is reused silently, so
 * without this, connecting while signed in as yourself would connect the assistant as you.
 *
 * <p>Wraps the framework's provider rather than using its {@code setAuthenticationValidator} hook:
 * the framework runs those validators early in the filter chain, before the signed-in user is
 * known, and then skips them here. The consent form needs no check of its own, because the
 * framework ties each pending consent to the user it was shown to.
 */
class CoachClientAuthenticationProvider implements AuthenticationProvider {

	private final AuthenticationProvider delegate;
	private final RegisteredClientRepository clients;

	CoachClientAuthenticationProvider(AuthenticationProvider delegate, RegisteredClientRepository clients) {
		this.delegate = delegate;
		this.clients = clients;
	}

	@Override
	public Authentication authenticate(Authentication authentication) {
		var request = (OAuth2AuthorizationCodeRequestAuthenticationToken) authentication;
		if (isSignedInAsSomeoneElse(request)) {
			throw new OAuth2AuthorizationCodeRequestAuthenticationException(new OAuth2Error(OAuth2ErrorCodes.ACCESS_DENIED,
					"You are signed in to Cadence with a different account. Use a private window and sign in as the AI coach.",
					null), request);
		}
		return delegate.authenticate(authentication);
	}

	private boolean isSignedInAsSomeoneElse(OAuth2AuthorizationCodeRequestAuthenticationToken request) {
		if (!(request.getPrincipal() instanceof Authentication principal)
				|| principal instanceof AnonymousAuthenticationToken || !principal.isAuthenticated()) {
			return false;
		}
		RegisteredClient client = clients.findByClientId(request.getClientId());
		// The error is sent to the redirect URI, so leave an unregistered one for the delegate to reject.
		if (client == null || !client.getRedirectUris().contains(request.getRedirectUri())) {
			return false;
		}
		String coachEmail = client.getClientSettings().getSetting(McpClientConfig.COACH_EMAIL_SETTING);
		return coachEmail != null && !coachEmail.equalsIgnoreCase(principal.getName());
	}

	@Override
	public boolean supports(Class<?> authentication) {
		return delegate.supports(authentication);
	}
}
