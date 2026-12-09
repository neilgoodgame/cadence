package com.cadence.api.uploads;

import static org.hamcrest.Matchers.containsString;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.multipart;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.io.ByteArrayOutputStream;
import java.util.List;
import java.util.Set;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.mock.web.MockMultipartFile;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Issue #665: {@code on_duplicate=replace} is rejected with 400 on both backends. This pins
 * the HTTP-level behavior through the real param binding, same as
 * {@link OnOverlapRequestParamIntegrationTest} does for on_overlap, including a case where
 * the parameter error wins over an unreadable-archive error (the backends' validation order
 * matches, so a client sees the same field either way).
 */
@AutoConfigureMockMvc
class OnDuplicateReplaceRejectedIntegrationTest extends IntegrationTest {

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;

	@Test
	void replaceIsRejectedOnTheBatchEndpoint() throws Exception {
		User athlete = new User();
		athlete.setEmail("on-dup-replace@example.cc");
		athlete.setName("Test User");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);
		String bearer = "Bearer " + accessTokenService
				.create(athlete,
						new CreateAccessTokenRequest("on-dup-replace-test", List.of("activities:write"), null, null),
						Set.of())
				.secret();

		ByteArrayOutputStream zipBytes = new ByteArrayOutputStream();
		try (ZipOutputStream zip = new ZipOutputStream(zipBytes)) {
			zip.putNextEntry(new ZipEntry("a.fit"));
			zip.write(new byte[] { 1, 2, 3 });
			zip.closeEntry();
		}
		MockMultipartFile file = new MockMultipartFile("file", "a.zip", "application/zip", zipBytes.toByteArray());

		mockMvc.perform(multipart("/v1/activities/batch").file(file).param("on_duplicate", "replace")
						.header("Authorization", bearer))
				.andExpect(status().isBadRequest())
				.andExpect(content().string(containsString("Only 'skip' is supported.")));
	}

	@Test
	void replaceIsReportedEvenWhenTheArchiveIsAlsoBad() throws Exception {
		// The parameter check runs before the archive is opened, so the client learns about
		// the unsupported mode regardless of what else is wrong with the request - the same
		// precedence backend's batch view uses.
		User athlete = new User();
		athlete.setEmail("on-dup-replace-corrupt@example.cc");
		athlete.setName("Test User");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);
		String bearer = "Bearer " + accessTokenService
				.create(athlete,
						new CreateAccessTokenRequest("on-dup-replace-test", List.of("activities:write"), null, null),
						Set.of())
				.secret();

		MockMultipartFile notAZip = new MockMultipartFile("file", "junk.zip", "application/zip",
				"not a zip".getBytes());

		mockMvc.perform(multipart("/v1/activities/batch").file(notAZip).param("on_duplicate", "replace")
						.header("Authorization", bearer))
				.andExpect(status().isBadRequest())
				.andExpect(content().string(containsString("Only 'skip' is supported.")));
	}
}
