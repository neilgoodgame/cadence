package com.cadence.api.uploads.batch;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.cadence.api.support.IntegrationTest;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadBatch;
import com.cadence.api.uploads.UploadBatchRepository;
import com.cadence.api.uploads.UploadBatchStatus;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;
import org.springframework.batch.core.BatchStatus;
import org.springframework.batch.core.job.JobExecution;
import org.springframework.batch.core.job.parameters.JobParametersBuilder;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;

/**
 * Issue #659: the last two children of a batch failing at the same moment must still complete
 * the batch. Each failed job's afterJob writes its upload's FAILED status and then asks the
 * finalizer whether the batch has settled. With the status write still uncommitted when the
 * finalizer counted pending children, each call saw the other child as PROCESSING, both
 * returned early, and the batch stayed PROCESSING forever.
 *
 * <p>Production can't produce this overlap today (UploadJobLauncher runs one job at a time), so
 * the test calls afterJob directly from two threads. It is deterministic, unlike a plain race:
 * both afterJob calls are held at the entry to
 * maybeFinalize until the other has reached it too, so both have written their status before
 * either counts. Before the fix that pins the losing interleaving every run.
 */
class UploadJobDoubleFailureIntegrationTest extends IntegrationTest {

	@Autowired
	private UploadJobExecutionListener listener;
	@MockitoSpyBean
	private UploadBatchFinalizer finalizer;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private UploadBatchRepository uploadBatchRepository;
	@Autowired
	private UploadRepository uploadRepository;

	private Upload processingChild(User athlete, UploadBatch batch, String name) {
		Upload upload = new Upload();
		upload.setAthlete(athlete);
		upload.setBatch(batch);
		upload.setFilename(name);
		upload.setFileHash("double-fail-659-" + name);
		upload.setStatus(UploadStatus.PROCESSING);
		return uploadRepository.save(upload);
	}

	private static JobExecution failedJobFor(Upload upload) {
		JobExecution execution = mock(JobExecution.class);
		when(execution.getJobParameters())
				.thenReturn(new JobParametersBuilder().addString("uploadId", upload.getId()).toJobParameters());
		when(execution.getStatus()).thenReturn(BatchStatus.FAILED);
		when(execution.getAllFailureExceptions()).thenReturn(List.of(new IllegalStateException("bad file")));
		return execution;
	}

	@Test
	void twoChildrenFailingTogetherStillCompleteTheBatch() throws Exception {
		User athlete = new User();
		athlete.setEmail("double-fail-659@example.cc");
		athlete.setName("Double Fail Test User");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);

		UploadBatch batch = new UploadBatch();
		batch.setAthlete(athlete);
		batch.setFilename("double-fail-659.zip");
		batch = uploadBatchRepository.save(batch);
		Upload first = processingChild(athlete, batch, "a.fit");
		Upload second = processingChild(athlete, batch, "b.fit");

		// Counted, so a stub that stops intercepting (the listener wired to something other than
		// this spy) fails the test rather than quietly leaving an unpinned two-thread race that
		// would mostly pass even with #659 reintroduced.
		AtomicInteger arrivals = new AtomicInteger();
		CyclicBarrier bothAtTheCheck = new CyclicBarrier(2);
		doAnswer(invocation -> {
			arrivals.incrementAndGet();
			bothAtTheCheck.await(30, TimeUnit.SECONDS);
			return invocation.callRealMethod();
		}).when(finalizer).maybeFinalize(anyString());

		ExecutorService pool = Executors.newFixedThreadPool(2);
		try {
			List<Future<?>> futures = new ArrayList<>();
			for (Upload child : List.of(first, second)) {
				JobExecution execution = failedJobFor(child);
				futures.add(pool.submit(() -> {
					listener.afterJob(execution);
					return null;
				}));
			}
			for (Future<?> future : futures) {
				future.get(60, TimeUnit.SECONDS);
			}
		}
		finally {
			pool.shutdownNow();
		}

		assertThat(arrivals).hasValue(2);
		assertThat(uploadRepository.findById(first.getId()).orElseThrow().getStatus()).isEqualTo(UploadStatus.FAILED);
		assertThat(uploadRepository.findById(second.getId()).orElseThrow().getStatus()).isEqualTo(UploadStatus.FAILED);
		assertThat(uploadBatchRepository.findById(batch.getId()).orElseThrow().getStatus())
				.isEqualTo(UploadBatchStatus.COMPLETED);
	}
}
