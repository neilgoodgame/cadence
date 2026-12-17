package com.cadence.api.security.oauth;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.common.config.CadenceProperties;
import org.junit.jupiter.api.Test;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;

/** An environment with no ChatGPT secret must not expose a client with a guessable one. */
class ChatGptClientConditionTest {

	@EnableConfigurationProperties(CadenceProperties.class)
	static class Properties {
	}

	private final ApplicationContextRunner runner = new ApplicationContextRunner()
			.withUserConfiguration(Properties.class, McpClientConfig.class)
			.withBean(PasswordEncoder.class, BCryptPasswordEncoder::new)
			.withPropertyValues("cadence.oauth.mcp-client-secret=claude-secret");

	@Test
	void blankSecretLeavesTheClientUnregistered() {
		runner.withPropertyValues("cadence.oauth.chatgpt-client-secret=")
				.run(context -> assertThat(context).hasBean("cadenceMcpClient").doesNotHaveBean("cadenceChatGptClient"));
	}

	@Test
	void configuredSecretRegistersTheClient() {
		runner.withPropertyValues("cadence.oauth.chatgpt-client-secret=chatgpt-secret")
				.run(context -> assertThat(context).hasBean("cadenceChatGptClient"));
	}
}
