package com.cadence.api.security.oauth;

import java.util.List;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClient;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClientRepository;

/**
 * Composes every {@link RegisteredClient} bean ({@link FirstPartyClientConfig},
 * {@link McpClientConfig}) into the one repository, together with the per-coach clients that
 * {@link CoachOAuthClientService} stores in the database.
 */
@Configuration
public class OAuthClientRepositoryConfig {

	@Bean
	public RegisteredClientRepository registeredClientRepository(List<RegisteredClient> clients, OAuthClientRepository coachClients) {
		return new CoachAwareRegisteredClientRepository(clients, coachClients);
	}
}
