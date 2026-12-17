package com.cadence.api.security.oauth;

import com.cadence.api.users.User;
import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.Id;
import jakarta.persistence.JoinColumn;
import jakarta.persistence.OneToOne;
import jakarta.persistence.Table;
import java.time.Instant;

/** An AI coach's own OAuth client - see {@link CoachOAuthClientService}. */
@Entity
@Table(name = "oauth_client")
public class OAuthClient {

	@Id
	@Column(name = "client_id", length = 40)
	private String clientId;

	@Column(name = "client_secret_hash", nullable = false, length = 100)
	private String clientSecretHash;

	@OneToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "coach_id", nullable = false)
	private User coach;

	@Column(nullable = false)
	private Instant created = Instant.now();

	protected OAuthClient() {
	}

	OAuthClient(String clientId, String clientSecretHash, User coach) {
		this.clientId = clientId;
		this.clientSecretHash = clientSecretHash;
		this.coach = coach;
	}

	public String getClientId() {
		return clientId;
	}

	public String getClientSecretHash() {
		return clientSecretHash;
	}

	public User getCoach() {
		return coach;
	}
}
