package com.cadence.api.uploads.batch;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.support.IntegrationTest;
import com.cadence.api.uploads.OnDuplicate;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadBatch;
import com.cadence.api.uploads.UploadIngestService;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadService;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.athletes.OverlapHandling;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.io.InputStream;
import java.time.Duration;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.jdbc.core.JdbcTemplate;

/**
 * Issue #656 review (parity): a batch zip that repeats one of its own files. Staging's duplicate
 * check (UploadIngestService.stageUpload) can't see a same-batch sibling - nothing is READY yet
 * while the batch stages - so ParseFileTasklet re-checks at job start and settles the second
 * copy as DUPLICATE of it instead of ingesting a second activity. Because UploadJobLauncher
 * serializes job execution, the first copy is committed READY before the second job starts, so
 * this is deterministic here. Mirrors backend's tasks.process_upload check, pinned there by
 * backend/uploads/tests/test_batch_upload_view.py::test_duplicate_file_within_batch_is_skipped.
 */
class InBatchDuplicateIntegrationTest extends IntegrationTest {

	@Autowired
	private UploadService uploadService;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private UploadRepository uploadRepository;
	@Autowired
	private JdbcTemplate jdbcTemplate;

	private byte[] marathonFixture() throws Exception {
		try (InputStream in = getClass().getClassLoader().getResourceAsStream("fit-fixtures/running_outdoor_marathon.fit")) {
			assertThat(in).isNotNull();
			return in.readAllBytes();
		}
	}

	private void awaitBatchTerminal(String batchId, int expectedCount) throws InterruptedException {
		long deadline = System.currentTimeMillis() + Duration.ofSeconds(60).toMillis();
		while (System.currentTimeMillis() < deadline) {
			List<Upload> children = uploadService.getBatchChildren(batchId);
			if (children.size() == expectedCount && children.stream()
					.allMatch(u -> u.getStatus() != UploadStatus.QUEUED && u.getStatus() != UploadStatus.PROCESSING)) {
				return;
			}
			Thread.sleep(100);
		}
		throw new AssertionError("Timed out waiting for the batch to finish processing");
	}

	@Test
	void secondCopyOfTheSameFileWithinABatchBecomesADuplicateNotASecondActivity() throws Exception {
		byte[] fitBytes = marathonFixture();

		// One athlete, one batch, the same file twice - the shape UploadConcurrencyIntegrationTest
		// deliberately avoids (distinct athletes there keep that test clear of any dedup).
		User athlete = new User();
		athlete.setEmail("inbatch-dedup@example.cc");
		athlete.setName("In-Batch Dedup User");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);

		UploadBatch batch = uploadService.createBatchUpload(athlete,
				List.of(new UploadIngestService.StagedFile("a.fit", fitBytes),
						new UploadIngestService.StagedFile("b.fit", fitBytes)),
				"inbatch-dupe.zip", OnDuplicate.SKIP, OverlapHandling.MARK);

		awaitBatchTerminal(batch.getId(), 2);

		List<Upload> children = uploadService.getBatchChildren(batch.getId());
		Upload first = children.stream().filter(u -> u.getFilename().equals("a.fit")).findFirst().orElseThrow();
		Upload second = children.stream().filter(u -> u.getFilename().equals("b.fit")).findFirst().orElseThrow();

		// The first copy ingests normally; the second settles as its duplicate, pointing at the
		// same activity - no second activity, no overlap pair, and the batch finalizes normally.
		assertThat(uploadRepository.findById(first.getId()).orElseThrow().getStatus()).isEqualTo(UploadStatus.READY);
		assertThat(second.getStatus()).isEqualTo(UploadStatus.DUPLICATE);
		assertThat(second.getActivity()).isNotNull();
		assertThat(second.getActivity().getId())
				.isEqualTo(uploadRepository.findById(first.getId()).orElseThrow().getActivity().getId());
		Long activityCount = jdbcTemplate.queryForObject(
				"select count(*) from activity where athlete_id = ?", Long.class, athlete.getId());
		assertThat(activityCount).isEqualTo(1L);
	}
}
