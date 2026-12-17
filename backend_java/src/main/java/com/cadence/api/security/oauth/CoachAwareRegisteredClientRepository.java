package com.cadence.api.security.oauth;

import java.util.List;
import org.springframework.security.oauth2.server.authorization.client.InMemoryRegisteredClientRepository;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClient;
import org.springframework.security.oauth2.server.authorization.client.RegisteredClientRepository;

/** The configured clients, then the AI coaches' own ones from the database. */
class CoachAwareRegisteredClientRepository implements RegisteredClientRepository {

	private final RegisteredClientRepository configuredClients;
	private final OAuthClientRepository coachClients;

	CoachAwareRegisteredClientRepository(List<RegisteredClient> configuredClients, OAuthClientRepository coachClients) {
		this.configuredClients = new InMemoryRegisteredClientRepository(configuredClients);
		this.coachClients = coachClients;
	}

	@Override
	public void save(RegisteredClient registeredClient) {
		throw new UnsupportedOperationException("Clients are created by CoachOAuthClientService.");
	}

	/** Every client uses its client id as its internal id too. */
	@Override
	public RegisteredClient findById(String id) {
		return findByClientId(id);
	}

	@Override
	public RegisteredClient findByClientId(String clientId) {
		RegisteredClient configured = configuredClients.findByClientId(clientId);
		if (configured != null) {
			return configured;
		}
		return coachClients.findByClientIdWithCoach(clientId).map(McpClientConfig::coachClient).orElse(null);
	}
}
