package com.cadence.api.security;

import com.cadence.api.common.error.ForbiddenException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.method.HandlerMethod;
import org.springframework.web.servlet.HandlerInterceptor;

/**
 * Issue #619: enforces {@link RestScopePolicy} on every REST controller call. Only applies to
 * annotated controller methods with a bound {@link AuthContext}; public routes (no context) and
 * non-controller handlers pass through untouched. A refusal is logged (credential kind, method,
 * path, required scopes - never the token) so a client hitting it is visible in the backend log.
 */
@Component
public class RestScopeInterceptor implements HandlerInterceptor {

	private static final Logger log = LoggerFactory.getLogger(RestScopeInterceptor.class);

	@Override
	public boolean preHandle(HttpServletRequest request, HttpServletResponse response, Object handler) {
		if (!(handler instanceof HandlerMethod)) {
			return true;
		}
		AuthContext context = AuthContextHolder.current().orElse(null);
		if (context == null) {
			return true;
		}
		String path = request.getRequestURI().substring(request.getContextPath().length());
		RestScopePolicy.requirement(request.getMethod(), path).ifPresent(requirement -> {
			if (!requirement.isMetBy(context.scopes())) {
				log.info("scope_denied credential={} method={} path={} required={}", context.credentialKind(),
						request.getMethod(), path, requirement.anyOf());
				throw new ForbiddenException("This action requires the " + requirement.describe() + ".");
			}
		});
		return true;
	}
}
