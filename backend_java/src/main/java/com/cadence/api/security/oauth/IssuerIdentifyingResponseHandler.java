package com.cadence.api.security.oauth;

import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2Error;
import org.springframework.security.oauth2.core.endpoint.OAuth2ParameterNames;
import org.springframework.security.oauth2.server.authorization.authentication.OAuth2AuthorizationCodeRequestAuthenticationException;
import org.springframework.security.oauth2.server.authorization.authentication.OAuth2AuthorizationCodeRequestAuthenticationToken;
import org.springframework.security.web.DefaultRedirectStrategy;
import org.springframework.security.web.RedirectStrategy;
import org.springframework.security.web.authentication.AuthenticationFailureHandler;
import org.springframework.security.web.authentication.AuthenticationSuccessHandler;
import org.springframework.util.StringUtils;
import org.springframework.web.util.UriComponentsBuilder;
import org.springframework.web.util.UriUtils;

/**
 * Sends {@code /oauth/authorize}'s redirects back to the client with the RFC 9207 {@code iss}
 * parameter, on success and on error. Spring Authorization Server has no support for it, so this
 * replaces the framework's own (private) response methods and otherwise behaves the same.
 *
 * <p>ChatGPT needs it: with {@code iss} it uses one fixed redirect URI, without it a different one
 * per connector, which a statically registered client can't list in advance. {@code iss} must equal
 * the metadata's {@code issuer} exactly, so both come from {@code cadence.oauth.issuer}.
 */
class IssuerIdentifyingResponseHandler implements AuthenticationSuccessHandler, AuthenticationFailureHandler {

	private final RedirectStrategy redirectStrategy = new DefaultRedirectStrategy();
	private final String issuer;

	IssuerIdentifyingResponseHandler(String issuer) {
		this.issuer = issuer;
	}

	@Override
	public void onAuthenticationSuccess(HttpServletRequest request, HttpServletResponse response,
			Authentication authentication) throws IOException {
		var authorization = (OAuth2AuthorizationCodeRequestAuthenticationToken) authentication;
		UriComponentsBuilder uri = UriComponentsBuilder.fromUriString(authorization.getRedirectUri());
		addParameter(uri, OAuth2ParameterNames.CODE, authorization.getAuthorizationCode().getTokenValue());
		addParameter(uri, OAuth2ParameterNames.STATE, authorization.getState());
		redirect(request, response, uri);
	}

	@Override
	public void onAuthenticationFailure(HttpServletRequest request, HttpServletResponse response,
			AuthenticationException exception) throws IOException {
		OAuth2Error error = ((OAuth2AuthenticationException) exception).getError();
		OAuth2AuthorizationCodeRequestAuthenticationToken authorization =
				exception instanceof OAuth2AuthorizationCodeRequestAuthenticationException requestException
						? requestException.getAuthorizationCodeRequestAuthentication() : null;
		// No redirect URI means the client or its redirect URI wasn't valid - never redirect then.
		if (authorization == null || !StringUtils.hasText(authorization.getRedirectUri())) {
			response.sendError(HttpStatus.BAD_REQUEST.value(), error.toString());
			return;
		}
		UriComponentsBuilder uri = UriComponentsBuilder.fromUriString(authorization.getRedirectUri());
		addParameter(uri, OAuth2ParameterNames.ERROR, error.getErrorCode());
		addParameter(uri, OAuth2ParameterNames.ERROR_DESCRIPTION, error.getDescription());
		addParameter(uri, OAuth2ParameterNames.ERROR_URI, error.getUri());
		addParameter(uri, OAuth2ParameterNames.STATE, authorization.getState());
		redirect(request, response, uri);
	}

	private void redirect(HttpServletRequest request, HttpServletResponse response, UriComponentsBuilder uri)
			throws IOException {
		addParameter(uri, "iss", issuer);
		redirectStrategy.sendRedirect(request, response, uri.build(true).toUriString());
	}

	private static void addParameter(UriComponentsBuilder uri, String name, String value) {
		if (StringUtils.hasText(value)) {
			uri.queryParam(name, UriUtils.encode(value, StandardCharsets.UTF_8));
		}
	}
}
