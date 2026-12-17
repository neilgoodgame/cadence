package com.cadence.api.security.oauth;

import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;

public interface OAuthClientRepository extends JpaRepository<OAuthClient, String> {

	@Query("select c from OAuthClient c join fetch c.coach where c.clientId = :clientId")
	Optional<OAuthClient> findByClientIdWithCoach(String clientId);

	void deleteByCoachId(String coachId);
}
