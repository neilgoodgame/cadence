package com.cadence.api.uploads.batch;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityOverlapDetectionService;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivitySourceService;
import com.cadence.api.activities.OverlapAction;
import com.cadence.api.activities.DistanceSource;
import com.cadence.api.activities.Lap;
import com.cadence.api.activities.LapRepository;
import com.cadence.api.activities.calc.EnvironmentSanitizer;
import com.cadence.api.activities.calc.RunningPowerSanitizer;
import com.cadence.api.athletes.OverlapHandling;
import com.cadence.api.athletes.RunningPowerSource;
import com.cadence.api.common.config.CadenceProperties;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.gear.GearMileageService;
import com.cadence.api.uploads.OnDuplicate;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadCalculations;
import com.cadence.api.uploads.UploadProcessingException;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.uploads.parsing.FileParserDispatcher;
import com.cadence.api.uploads.parsing.NoActivityDataException;
import com.cadence.api.uploads.parsing.ParsedActivity;
import com.cadence.api.users.User;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.format.DateTimeFormatter;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import org.springframework.batch.core.ExitStatus;
import org.springframework.batch.core.step.StepContribution;
import org.springframework.batch.core.scope.context.ChunkContext;
import org.springframework.batch.core.step.tasklet.Tasklet;
import org.springframework.batch.infrastructure.repeat.RepeatStatus;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

@Component
public class ParseFileTasklet implements Tasklet {

	private static final Map<Sport, String> SPORT_LABELS = Map.of(
			Sport.BIKE, "Bike",
			Sport.RUN, "Run",
			Sport.SWIM, "Swim",
			Sport.WALK, "Walk",
			Sport.ROW, "Row",
			Sport.MULTISPORT, "Multisport",
			Sport.TRANSITION, "Transition");
	private static final DateTimeFormatter DATE_FORMAT = DateTimeFormatter.ofPattern("yyyy-MM-dd");

	/** Step exit code routing metadata-stub files to the job's clean skip end (see UploadJobConfig). */
	static final String EXIT_NO_ACTIVITY_DATA = "NO_ACTIVITY_DATA";

	/** Step exit code routing a batch child that turned out to repeat an already-ingested upload
	 * to the same clean skip end (see UploadJobFactory). */
	static final String EXIT_DUPLICATE = "DUPLICATE";

	private final UploadJobContextRegistry contextRegistry;
	private final UploadRepository uploadRepository;
	private final ActivityRepository activityRepository;
	private final LapRepository lapRepository;
	private final CadenceProperties properties;
	private final GearMileageService gearMileageService;
	private final ActivityOverlapDetectionService overlapDetectionService;
	private final ActivitySourceService activitySourceService;

	public ParseFileTasklet(UploadJobContextRegistry contextRegistry, UploadRepository uploadRepository,
			ActivityRepository activityRepository, LapRepository lapRepository, CadenceProperties properties,
			GearMileageService gearMileageService, ActivityOverlapDetectionService overlapDetectionService,
			ActivitySourceService activitySourceService) {
		this.contextRegistry = contextRegistry;
		this.uploadRepository = uploadRepository;
		this.activityRepository = activityRepository;
		this.lapRepository = lapRepository;
		this.properties = properties;
		this.gearMileageService = gearMileageService;
		this.overlapDetectionService = overlapDetectionService;
		this.activitySourceService = activitySourceService;
	}

	@Override
	@Transactional
	public RepeatStatus execute(StepContribution contribution, ChunkContext chunkContext) throws Exception {
		String uploadId = chunkContext.getStepContext().getStepExecution().getJobParameters().getString("uploadId");
		UploadJobContext context = contextRegistry.forUpload(uploadId);
		Upload upload = uploadRepository.findById(context.getUploadId())
				.orElseThrow(() -> new NotFoundException("No such upload."));

		// Issue #656 review (parity nit): a zip that repeats one of its own files, or repeats a
		// file of another batch that was still being processed at this one's staging time. The
		// staging duplicate check (UploadIngestService.stageUpload) can't see either - no child
		// is READY yet while a batch is staging - so re-check at job start, after any earlier
		// copy's job has committed. Job execution is one-at-a-time (UploadJobLauncher), which
		// makes this deterministic here. Mirrors backend's tasks.process_upload. The current
		// upload can never be its own match here: it is QUEUED, the finder wants READY with an
		// activity.
		if (upload.getBatch() != null && upload.getBatch().getOnDuplicate() == OnDuplicate.SKIP) {
			Optional<Upload> prior = uploadRepository
					.findFirstByAthleteIdAndFileHashAndStatusAndActivityIsNotNullOrderByReceivedAtDesc(
							upload.getAthlete().getId(), upload.getFileHash(), UploadStatus.READY);
			if (prior.isPresent()) {
				upload.setStatus(UploadStatus.DUPLICATE);
				upload.setActivity(prior.get().getActivity());
				upload.setProgress(1.0);
				upload.setCompletedAt(Instant.now());
				uploadRepository.save(upload);
				contribution.setExitStatus(new ExitStatus(EXIT_DUPLICATE));
				return RepeatStatus.FINISHED;
			}
		}

		upload.setStatus(UploadStatus.PROCESSING);
		upload.setProgress(0.0);
		uploadRepository.save(upload);

		List<ParsedActivity> parsedActivities;
		Path path = Path.of(properties.uploads().mediaRoot(), upload.getStoredPath());
		try (InputStream in = Files.newInputStream(path)) {
			parsedActivities = FileParserDispatcher.parse(in, upload.getFilename());
		}
		catch (NoActivityDataException e) {
			// Garmin account exports mix metadata-stub FITs (no activity data) in with real
			// activities; a bulk import can hit these a thousand times over, so failing the job
			// for each would flood the logs with error traces. Settle the upload as skipped here
			// and steer the job to its clean skip end instead of through the failure machinery.
			// A deliberate single-file upload still fails loudly.
			if (upload.getBatch() != null) {
				upload.setStatus(UploadStatus.SKIPPED);
				upload.setCompletedAt(Instant.now());
				uploadRepository.save(upload);
				contribution.setExitStatus(new ExitStatus(EXIT_NO_ACTIVITY_DATA));
				return RepeatStatus.FINISHED;
			}
			throw new UploadProcessingException("no_activity_data", e.getMessage());
		}
		catch (Exception e) {
			throw new UploadProcessingException("corrupt_file", e.getMessage());
		}
		if (parsedActivities.get(0).samples().isEmpty()) {
			throw new UploadProcessingException("empty_file", "No samples found in file.");
		}

		// A multisport file arrives parent-first; every leg links back to the parent. The
		// parent carries the upload's weight/fluids while the shoe goes to the run/walk legs
		// it was actually worn for (a single-activity upload keeps all of them, as before).
		boolean multisport = parsedActivities.size() > 1;
		Activity parent = null;
		// Issue #498: resolved once per upload (not per request) at batch-creation time for a
		// batch upload - UploadBatch.overlapHandling is never null past that point. A single-file
		// upload instead falls back from its own per-request override to the athlete's default.
		OverlapHandling overlapMode = upload.getBatch() != null
				? upload.getBatch().getOverlapHandling()
				: (upload.getOnOverlap() != null ? upload.getOnOverlap() : upload.getAthlete().getOverlapHandling());
		for (ParsedActivity rawParsed : parsedActivities) {
			// Dropped here, before a Record is ever written, rather than left for a later
			// recompute to clean up - see RunningPowerSanitizer's Javadoc for the failure mode
			// (an implausible single-sample power spike a footpod occasionally emits).
			// selectRunningPowerSource runs first: it resolves the two power candidates
			// (native/Stryd) down to the one the athlete actually trusts for Record.power, so
			// sanitizeRunningPower's spike-clipping below applies to whichever source was
			// actually chosen, not always the native field. The other candidate isn't lost -
			// see the ActivitySourceService#createParseTimeRunningPowerSource call below, which
			// keeps it (raw, unsanitized) once this activity is saved.
			ParsedActivity selected = selectRunningPowerSource(rawParsed, upload.getAthlete());
			ParsedActivity parsed = sanitizeEnvironment(sanitizeRunningPower(selected, upload.getAthlete().getMaxRunningPowerWatts()));
			boolean isChild = multisport && parent != null;
			Activity activity = new Activity();
			activity.setAthlete(upload.getAthlete());
			activity.setSport(parsed.sport());
			activity.setEnvironment(parsed.environment());
			activity.setHasGps(parsed.hasGps());
			activity.setName(SPORT_LABELS.getOrDefault(parsed.sport(), "Activity") + " on "
					+ DATE_FORMAT.format(parsed.startDate().atZone(ZoneOffset.UTC)));
			activity.setStartDate(parsed.startDate());
			activity.setSource(parsed.source() != null ? parsed.source() : "");
			activity.setDevice(parsed.device() != null ? parsed.device() : "");
			int movingTime = UploadCalculations.movingTime(parsed.samples());
			activity.setMovingTime(movingTime);
			// Prefer the device's own wall-clock elapsed time (includes pauses) - falls back to
			// the record stream's own span when the file didn't carry one (GPX/TCX, or a FIT
			// with no session message at all) - see ParsedActivity#elapsedSeconds's Javadoc.
			activity.setElapsedSeconds(parsed.elapsedSeconds() != null ? parsed.elapsedSeconds() : movingTime);
			activity.setDistanceKm(UploadCalculations.totalDistanceKm(parsed.samples(), parsed.laps()));
			activity.setDistanceSource(parsed.distanceSource() != null
					? parsed.distanceSource()
					: (parsed.hasGps() ? DistanceSource.GPS : DistanceSource.MANUAL));
			// Only FIT-sourced runs carry the native-vs-Stryd ambiguity selectRunningPowerSource
			// resolves below - every other sport/format has nothing to record here.
			activity.setPowerSource(parsed.sport() == Sport.RUN && "fit".equals(parsed.source())
					? upload.getAthlete().getRunningPowerSource()
					: null);
			activity.setAscent(UploadCalculations.totalAscent(parsed.samples()));
			activity.setTotalDescent(UploadCalculations.totalDescent(parsed.samples()));
			if (isChild) {
				activity.setParentActivity(parent);
			}
			else {
				activity.setStartWeightKg(upload.getWeightBeforeKg());
				activity.setEndWeightKg(upload.getWeightAfterKg());
				activity.setFluidsMl(upload.getFluidsMl());
			}
			boolean wearsShoe = multisport
					? (isChild && (parsed.sport() == Sport.RUN || parsed.sport() == Sport.WALK))
					: true;
			if (wearsShoe) {
				activity.setShoe(upload.getShoe());
			}
			activityRepository.save(activity);
			// Issue #503 (phase 2): rawParsed (not parsed/selected) still carries both the
			// native (Sample.power) and Stryd (Sample.powerStryd) readings untouched -
			// selectRunningPowerSource above builds a *new* ParsedActivity rather than mutating
			// this one. Keep whichever one the athlete's current preference didn't select, so a
			// later preference change can re-designate it instead of only filtering this run out.
			if (activity.getSport() == Sport.RUN && "fit".equals(parsed.source())) {
				boolean preferNative = upload.getAthlete().getRunningPowerSource() == RunningPowerSource.NATIVE;
				List<Integer> tSeries = rawParsed.samples().stream().map(ParsedActivity.Sample::t).toList();
				List<Integer> otherValues = rawParsed.samples().stream()
						.map(preferNative ? ParsedActivity.Sample::powerStryd : ParsedActivity.Sample::power).toList();
				activitySourceService.createParseTimeRunningPowerSource(activity, tSeries, otherValues,
						preferNative ? RunningPowerSource.STRYD : RunningPowerSource.NATIVE);
			}
			if (activity.getShoe() != null) {
				gearMileageService.applyShoeChange(null, activity.getShoe().getId(), activity.getDistanceKm());
			}
			if (multisport && parent == null) {
				parent = activity;
			}

			// Only ever meaningful for a single-activity upload in practice - a multisport
			// parent/leg is excluded inside the service itself (see isMultisportLinked there).
			// Reported on the upload below; at most one pair is kept (see MAX_PAIRS_PER_ACTIVITY's
			// own Javadoc for why more than one is already a rare edge case worth bounding, not
			// fully reporting).
			var overlaps = overlapDetectionService.detectAndResolve(activity, overlapMode);
			if (!overlaps.isEmpty()) {
				var first = overlaps.get(0);
				upload.setOverlapOtherActivityId(first.otherActivityId());
				upload.setOverlapAction(first.action());
				// A duplicate auto-marked here can retroactively disqualify a best effort from
				// the threshold ledger just like a manual markDuplicate does - skip for a batch
				// child; UploadBatchFinalizer runs this once for the whole batch instead of once
				// per file. Deliberately NOT done inline: rebuilding every threshold ledger and
				// re-rating the athlete's whole TSS history inside this step's transaction left
				// the upload stuck at "queued" for minutes (and blocked the single upload
				// worker). DuplicateRecomputeTasklet runs it after the upload is READY instead,
				// scoped to just the fields the demoted duplicate actually defined.
				if (first.action() == OverlapAction.MARKED && upload.getBatch() == null) {
					String demotedId = activity.getId().equals(first.primaryActivityId())
							? first.otherActivityId() : activity.getId();
					context.requestDuplicateRecompute(demotedId, activity.getSport());
				}
			}

			for (ParsedActivity.LapSummary lapSummary : parsed.laps()) {
				Lap lap = new Lap();
				lap.setActivity(activity);
				lap.setIndex(lapSummary.index());
				lap.setDuration(lapSummary.duration());
				lap.setDistanceKm(lapSummary.distanceKm());
				lap.setAvgHr(lapSummary.avgHr());
				lap.setAvgPower(lapSummary.avgPower());
				lapRepository.save(lap);
			}

			context.addSegment(parsed, activity.getId());
		}
		uploadRepository.save(upload);
		return RepeatStatus.FINISHED;
	}

	/** Applies {@link RunningPowerSanitizer}'s ceiling to the in-memory samples before a Record row,
	 * lap average, or any ingest-time derived stat is built from them - see its Javadoc for the
	 * failure mode. Note this doesn't touch {@code parsed.laps()}' own avgPower (computed upstream
	 * in FitFileParser from the unsanitized samples) - a lap containing a spike still reports a
	 * skewed average; only the per-second series consumers (best efforts, duration curves,
	 * normalized power, threshold history, the activity chart) are protected. */
	/** Resolves each running sample's power to *only* the athlete's preferred source
	 * (User.getRunningPowerSource()) for {@code Record.power}/this activity's own stats - the
	 * other candidate isn't used as a fallback for a momentary gap, and isn't touched by this
	 * method at all (it builds a new {@link ParsedActivity}, leaving the one passed in
	 * untouched). FitFileParser keeps both {@code power} (native) and {@code powerStryd}
	 * (Stryd's own developer field) distinct through parsing specifically because it has no
	 * athlete context to choose between them; this is where that choice actually happens, now
	 * that {@code athlete} is in scope. Issue #503 (phase 2): the caller separately keeps the
	 * *other* candidate too, reading it from the original (this method's own parameter, not its
	 * return value) - see the {@code ActivitySourceService#createParseTimeRunningPowerSource}
	 * call right after this activity is saved.
	 *
	 * <p>Only meaningful for FIT files, where the ambiguity exists at all - a TCX/GPX file has
	 * a single power field with no source to distinguish, so this passes those through
	 * unchanged. */
	private static ParsedActivity selectRunningPowerSource(ParsedActivity parsed, User athlete) {
		if (parsed.sport() != Sport.RUN || !"fit".equals(parsed.source())) {
			return parsed;
		}
		boolean preferNative = athlete.getRunningPowerSource() == RunningPowerSource.NATIVE;
		List<ParsedActivity.Sample> samples = new ArrayList<>(parsed.samples().size());
		for (ParsedActivity.Sample s : parsed.samples()) {
			Integer resolved = preferNative ? s.power() : s.powerStryd();
			samples.add(new ParsedActivity.Sample(s.t(), s.lat(), s.lng(), s.altitude(), s.distanceKm(),
					s.heartrate(), s.cadence(), resolved, s.speed(), s.airTemp(), s.humidity(),
					s.coreTemp(), s.skinTemp(), s.heatStrain(), s.leftBalancePct(), s.powerStryd()));
		}
		return new ParsedActivity(parsed.sport(), parsed.environment(), parsed.hasGps(), parsed.startDate(),
				parsed.source(), parsed.device(), parsed.distanceSource(), samples, parsed.laps(),
				parsed.aerobicTrainingEffect(), parsed.anaerobicTrainingEffect(), parsed.elapsedSeconds());
	}

	private static ParsedActivity sanitizeRunningPower(ParsedActivity parsed, int maxRunningPowerWatts) {
		if (parsed.sport() != Sport.RUN) {
			return parsed;
		}
		List<Integer> sanitizedPower = RunningPowerSanitizer.sanitize(
				parsed.samples().stream().map(ParsedActivity.Sample::power).toList(), parsed.sport(), maxRunningPowerWatts);
		List<ParsedActivity.Sample> samples = new ArrayList<>(parsed.samples().size());
		for (int i = 0; i < parsed.samples().size(); i++) {
			ParsedActivity.Sample s = parsed.samples().get(i);
			samples.add(new ParsedActivity.Sample(s.t(), s.lat(), s.lng(), s.altitude(), s.distanceKm(),
					s.heartrate(), s.cadence(), sanitizedPower.get(i), s.speed(), s.airTemp(), s.humidity(),
					s.coreTemp(), s.skinTemp(), s.heatStrain(), s.leftBalancePct(), s.powerStryd()));
		}
		return new ParsedActivity(parsed.sport(), parsed.environment(), parsed.hasGps(), parsed.startDate(),
				parsed.source(), parsed.device(), parsed.distanceSource(), samples, parsed.laps(),
				parsed.aerobicTrainingEffect(), parsed.anaerobicTrainingEffect(), parsed.elapsedSeconds());
	}

	/** Applies {@link EnvironmentSanitizer} to the in-memory samples before a Record row or any
	 * ingest-time derived stat (avg air temp/humidity) is built from them - see its Javadoc for
	 * the failure mode (a Stryd ambient-sensor pairing failure reporting a flat 0°C/0% for an
	 * entire activity instead of omitting the reading). */
	private static ParsedActivity sanitizeEnvironment(ParsedActivity parsed) {
		if (parsed.sport() != Sport.RUN) {
			return parsed;
		}
		List<Integer> humiditySeries = parsed.samples().stream().map(ParsedActivity.Sample::humidity).toList();
		List<Double> sanitizedAirTemp = EnvironmentSanitizer.sanitizeAirTemp(
				parsed.samples().stream().map(ParsedActivity.Sample::airTemp).toList(), humiditySeries);
		List<Integer> sanitizedHumidity = EnvironmentSanitizer.sanitizeHumidity(humiditySeries);
		List<ParsedActivity.Sample> samples = new ArrayList<>(parsed.samples().size());
		for (int i = 0; i < parsed.samples().size(); i++) {
			ParsedActivity.Sample s = parsed.samples().get(i);
			samples.add(new ParsedActivity.Sample(s.t(), s.lat(), s.lng(), s.altitude(), s.distanceKm(),
					s.heartrate(), s.cadence(), s.power(), s.speed(), sanitizedAirTemp.get(i), sanitizedHumidity.get(i),
					s.coreTemp(), s.skinTemp(), s.heatStrain(), s.leftBalancePct(), s.powerStryd()));
		}
		return new ParsedActivity(parsed.sport(), parsed.environment(), parsed.hasGps(), parsed.startDate(),
				parsed.source(), parsed.device(), parsed.distanceSource(), samples, parsed.laps(),
				parsed.aerobicTrainingEffect(), parsed.anaerobicTrainingEffect(), parsed.elapsedSeconds());
	}
}
