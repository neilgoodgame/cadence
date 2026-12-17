package com.cadence.api.security.oauth;

import com.cadence.api.users.User;
import java.security.SecureRandom;
import java.util.HexFormat;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Issues each AI coach its own OAuth client, so an assistant that signs in over OAuth needs no
 * server configuration, and withdrawing one coach leaves every other assistant connected.
 */
@Service
public class CoachOAuthClientService {

	static final String CLIENT_ID_PREFIX = "cadence-coach-";
	private static final SecureRandom RANDOM = new SecureRandom();

	private final OAuthClientRepository clientRepository;
	private final OAuthAuthorizationRepository authorizationRepository;
	private final PasswordEncoder passwordEncoder;

	public CoachOAuthClientService(OAuthClientRepository clientRepository,
			OAuthAuthorizationRepository authorizationRepository, PasswordEncoder passwordEncoder) {
		this.clientRepository = clientRepository;
		this.authorizationRepository = authorizationRepository;
		this.passwordEncoder = passwordEncoder;
	}

	/** {@code clientSecret} is only ever available here - just its hash is stored. */
	public record IssuedClient(String clientId, String clientSecret) {
	}

	@Transactional
	public IssuedClient issueFor(User coach) {
		String clientId = CLIENT_ID_PREFIX + randomHex(8);
		// 64 characters: BCrypt accepts at most 72 bytes.
		String secret = randomHex(32);
		clientRepository.save(new OAuthClient(clientId, passwordEncoder.encode(secret), coach));
		return new IssuedClient(clientId, secret);
	}

	/** Also drops the coach's issued tokens: they can't be loaded once their client is gone. */
	@Transactional
	public void revokeFor(User coach) {
		authorizationRepository.deleteByPrincipalName(coach.getEmail());
		clientRepository.deleteByCoachId(coach.getId());
	}

	private static String randomHex(int bytes) {
		byte[] value = new byte[bytes];
		RANDOM.nextBytes(value);
		return HexFormat.of().formatHex(value);
	}
}
