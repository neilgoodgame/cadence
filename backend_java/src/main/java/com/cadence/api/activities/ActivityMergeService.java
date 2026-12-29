package com.cadence.api.activities;

import com.cadence.api.activities.ActivityMergeApplyService.FieldRewriteCounts;
import com.cadence.api.activities.ActivityMergeApplyService.NullPolicy;
import com.cadence.api.activities.calc.ActivityMergeAlignmentCalculator;
import com.cadence.api.activities.calc.ActivityMergeAlignmentCalculator.AlignmentResult;
import com.cadence.api.activities.calc.ActivityMergeAlignmentCalculator.Sample;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdRebuildJob;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.common.error.ValidationException;
import jakarta.persistence.EntityManager;
import jakarta.persistence.PersistenceContext;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.Comparator;
import java.util.EnumSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/**
 * Issue #501 (phase 1, part 4): the merge orchestrator - resolves (or accepts an override of)
 * the time offset, rewrites the target's fields from the source, runs the shared
 * post-processing chain, optionally hides the source as a #498 duplicate, and records a
 * {@link Merge} audit row.
 *
 * <p>{@code preview=true} runs the exact same code inside this method's own transaction, then
 * throws {@link MergePreviewRollbackSignal} to force a rollback instead of returning normally -
 * see that class's Javadoc, and athletes' {@code PreviewRollbackSignal} it mirrors, for why a
 * nested rollback-only flag doesn't work here. So preview and a real merge can never disagree
 * about outcome, and preview has zero side effects even though it isn't a separate,
 * hand-simulated computation. Mirrors backend's activities/merge_service.py - keep the two in
 * sync when changing either.
 */
@Service
public class ActivityMergeService {

	public record ActivitySummary(Integer avgPower, Integer normPower, Double intensity, int tss) {
	}

	/** {@code thresholdRebuild} says what happened to the athlete-wide threshold-ledger/TSS
	 * rebuild: {@link #REBUILD_QUEUED} (poll {@code thresholdRebuildJobId}), {@link
	 * #REBUILD_SKIPPED}, {@link #REBUILD_DONE} (ran inline), or {@link #REBUILD_NOT_NEEDED} (nothing
	 * the merge changed can define a threshold). Null for a preview. */
	public record MergeResult(String mergeId, int offsetSeconds, Double alignmentScore,
			Map<String, FieldRewriteCounts> fieldCounts, ActivitySummary before, ActivitySummary after,
			boolean sourceHidden, String attachedSourceId, String thresholdRebuild, String thresholdRebuildJobId,
			Integer thresholdRebuildActivityCount, Integer thresholdRebuildActivityCountHidingSource) {

		public MergeResult(String mergeId, int offsetSeconds, Double alignmentScore,
				Map<String, FieldRewriteCounts> fieldCounts, ActivitySummary before, ActivitySummary after,
				boolean sourceHidden, String attachedSourceId, String thresholdRebuild, String thresholdRebuildJobId,
				Integer thresholdRebuildActivityCount) {
			this(mergeId, offsetSeconds, alignmentScore, fieldCounts, before, after, sourceHidden, attachedSourceId,
					thresholdRebuild, thresholdRebuildJobId, thresholdRebuildActivityCount, null);
		}

		public MergeResult(String mergeId, int offsetSeconds, Double alignmentScore,
				Map<String, FieldRewriteCounts> fieldCounts, ActivitySummary before, ActivitySummary after,
				boolean sourceHidden, String attachedSourceId, String thresholdRebuild, String thresholdRebuildJobId) {
			this(mergeId, offsetSeconds, alignmentScore, fieldCounts, before, after, sourceHidden, attachedSourceId,
					thresholdRebuild, thresholdRebuildJobId, null);
		}

		// Pre-#503 callers/tests never pass attachedSourceId (only ever non-null for a real,
		// non-preview copyMode=ATTACH) - keeps every existing positional construction valid.
		public MergeResult(String mergeId, int offsetSeconds, Double alignmentScore,
				Map<String, FieldRewriteCounts> fieldCounts, ActivitySummary before, ActivitySummary after,
				boolean sourceHidden) {
			this(mergeId, offsetSeconds, alignmentScore, fieldCounts, before, after, sourceHidden, null);
		}

		public MergeResult(String mergeId, int offsetSeconds, Double alignmentScore,
				Map<String, FieldRewriteCounts> fieldCounts, ActivitySummary before, ActivitySummary after,
				boolean sourceHidden, String attachedSourceId) {
			this(mergeId, offsetSeconds, alignmentScore, fieldCounts, before, after, sourceHidden, attachedSourceId,
					null, null);
		}
	}

	public static final String REBUILD_QUEUED = "queued";
	public static final String REBUILD_SKIPPED = "skipped";
	public static final String REBUILD_DONE = "done";
	public static final String REBUILD_NOT_NEEDED = "not_needed";

	private record RebuildOutcome(String status, String jobId) {
	}

	/** Issue #501 (phase 3): a target's currently active merge, for {@code get_merge}/{@code
	 * list_merges}. {@code sourceId}/{@code sourceName} are null if the source activity has since
	 * been deleted outright (the {@link Merge#getSourceActivity} association is SET_NULL, not
	 * CASCADE - see that field's own Javadoc). {@code copyMode}/{@code attachedSourceId} (issue
	 * #542) are always OVERWRITE/null for a merge created before that fix shipped, except for
	 * backfilled attach rows. */
	public record MergeRecord(String mergeId, String sourceId, String sourceName, List<String> fields,
			NullPolicy nullPolicy, Integer offsetSeconds, Double alignmentScore,
			Map<String, FieldRewriteCounts> fieldCounts, boolean sourceHidden, Instant createdAt,
			MergeCopyMode copyMode, String attachedSourceId) {
	}

	private final ActivityRepository activityRepository;
	private final RecordRepository recordRepository;
	private final MergeRepository mergeRepository;
	private final ActivitySourceRepository sourceRepository;
	private final StreamPatchRepository streamPatchRepository;
	private final ActivityService activityService;
	private final ActivityMergeApplyService mergeApplyService;
	private final ActivityPostProcessingService postProcessingService;
	private final ActivitySourceService sourceService;
	private final ThresholdRebuildJobService thresholdRebuildJobService;

	private final com.cadence.api.common.AthleteRebuildLock rebuildLock;
	@PersistenceContext
	private EntityManager entityManager;

	public ActivityMergeService(ActivityRepository activityRepository, RecordRepository recordRepository,
			MergeRepository mergeRepository, ActivitySourceRepository sourceRepository,
			StreamPatchRepository streamPatchRepository, ActivityService activityService,
			ActivityMergeApplyService mergeApplyService, ActivityPostProcessingService postProcessingService,
			ActivitySourceService sourceService, ThresholdRebuildJobService thresholdRebuildJobService,
			com.cadence.api.common.AthleteRebuildLock rebuildLock) {
		this.thresholdRebuildJobService = thresholdRebuildJobService;
		this.rebuildLock = rebuildLock;
		this.activityRepository = activityRepository;
		this.recordRepository = recordRepository;
		this.mergeRepository = mergeRepository;
		this.sourceRepository = sourceRepository;
		this.streamPatchRepository = streamPatchRepository;
		this.activityService = activityService;
		this.mergeApplyService = mergeApplyService;
		this.sourceService = sourceService;
		this.postProcessingService = postProcessingService;
	}

	private boolean isMultisportLinked(Activity activity) {
		return activity.getSport() == Sport.MULTISPORT || activity.getSport() == Sport.TRANSITION
				|| activity.getParentActivity() != null;
	}

	/** True when {@code source} is already hidden as a duplicate of exactly {@code target}, e.g.
	 * marked that way by ingest-time overlap handling before the athlete came to merge the pair.
	 * Hiding it again would be a no-op, so the merge proceeds without hiding and without
	 * recording {@code sourceHidden}: an undo then leaves the pre-existing mark alone instead of
	 * un-hiding something this merge never hid. */
	private static boolean alreadyHiddenUnder(Activity source, Activity target) {
		return source.getPrimaryActivity() != null && source.getPrimaryActivity().getId().equals(target.getId());
	}

	private void validate(Activity target, Activity source, List<String> fields, boolean hideSource) {
		if (target.getId().equals(source.getId())) {
			throw new ValidationException("An activity cannot be merged with itself.", "source_id");
		}
		if (!target.getAthlete().getId().equals(source.getAthlete().getId())) {
			throw new ValidationException("Both activities must belong to the same athlete.", "source_id");
		}
		if (fields.isEmpty()) {
			throw new ValidationException("At least one field must be selected.", "fields");
		}
		List<String> unknown = fields.stream().filter(f -> !ActivityMergeApplyService.isKnownField(f)).toList();
		if (!unknown.isEmpty()) {
			throw new ValidationException("Unknown field(s): " + String.join(", ", unknown), "fields");
		}
		if (hideSource) {
			String refusal = hideRefusal(target, source);
			if (refusal != null) {
				throw new ValidationException(refusal, "source_id");
			}
		}
	}

	/** An INLINE merge (ingest-time auto-merge) runs the athlete-wide rebuild in its own
	 * transaction, which takes the athlete's rebuild lock. Taken there - after this merge has
	 * written the target's rows - it would be waited for while holding row locks a background
	 * rebuild may need, and neither would give way until the lock wait ran out. So it is taken
	 * here, before anything is written (issue #648). */
	private void lockBeforeWritingIfInline(Activity target, Activity source, List<String> fields, boolean hideSource,
			boolean preview, ThresholdRebuildMode thresholdRebuild) {
		if (!preview && thresholdRebuild == ThresholdRebuildMode.INLINE) {
			rebuildLock.acquire(target.getAthlete().getId());
			// The wait can be long (up to the background wait) and the pair was validated before
			// it, so read it again and check again now the lock is held: the source may meanwhile
			// have been hidden under another activity, say.
			entityManager.refresh(target);
			entityManager.refresh(source);
			validate(target, source, fields, hideSource);
		}
	}

	/** Why hideSource can't apply to this pair, or null if it can. */
	private String hideRefusal(Activity target, Activity source) {
		// Already a duplicate of *this* target (e.g. auto-marked at import) is fine - see
		// alreadyHiddenUnder; only a duplicate of some other activity is refused.
		if (source.getPrimaryActivity() != null && !alreadyHiddenUnder(source, target)) {
			return "This activity is already a duplicate of another activity.";
		}
		if (isMultisportLinked(source) || isMultisportLinked(target)) {
			return "Multisport sessions and their legs cannot be hidden as duplicates.";
		}
		return null;
	}

	/** A preview sends hideSource only so its activity count leaves the hidden source out (issue
	 * #648). One that can't apply is ignored there rather than failing the whole preview - the merge
	 * itself still refuses it, with the reason. Mirrors Django's _preview_hide_source. */
	private boolean previewHideSource(Activity target, Activity source, boolean hideSource, boolean preview) {
		return hideSource && !(preview && hideRefusal(target, source) != null);
	}

	private record OffsetResolution(int offsetSeconds, Double score) {
	}

	/** An explicit override skips alignment entirely - its score is reported as null, since
	 * nothing was actually correlated. */
	private OffsetResolution resolveOffset(Activity target, Activity source, Integer offsetSecondsOverride) {
		if (offsetSecondsOverride != null) {
			return new OffsetResolution(offsetSecondsOverride, null);
		}
		int initialOffset = (int) Duration.between(target.getStartDate(), source.getStartDate()).toSeconds();
		List<Sample> targetSamples = toSamples(recordRepository.findByActivityIdOrderByT(target.getId()));
		List<Sample> sourceSamples = toSamples(recordRepository.findByActivityIdOrderByT(source.getId()));
		AlignmentResult result = ActivityMergeAlignmentCalculator.align(targetSamples, sourceSamples, initialOffset);
		return new OffsetResolution(result.offsetSeconds(), result.score());
	}

	private List<Sample> toSamples(List<Record> records) {
		return records.stream().map(r -> new Sample(r.getT(), r.getCadence(), r.getPower())).toList();
	}

	private ActivitySummary summarize(Activity activity) {
		return new ActivitySummary(activity.getAvgPower(), activity.getNormPower(), activity.getIntensity(),
				activity.getTss());
	}

	/** {@code REQUIRES_NEW}, not the default {@code REQUIRED}: issue #501 phase 4's automatic
	 * merge-on-ingest calls this (via {@link ActivityMergeOrchestrator}) from inside {@code
	 * ActivityOverlapDetectionService}'s own already-{@code @Transactional} method, to preview a
	 * candidate merge's alignment score before deciding whether to apply it for real. With plain
	 * {@code REQUIRED}, {@code preview=true}'s rollback-forcing {@link
	 * MergePreviewRollbackSignal} would join (not open) that caller's transaction and mark the
	 * *whole thing* rollback-only - the signal being caught one level up never undoes that, so
	 * the outer transaction would fail to commit even once a later call in the same chain legitimately
	 * applies a real merge. {@code REQUIRES_NEW} gives every call (preview or real) its own
	 * isolated transaction, so a preview's rollback can never affect anything else - this exactly
	 * matches every *existing* caller's behavior too (the REST controller and MCP tool are never
	 * themselves transactional, so {@code REQUIRED} already always opened a fresh transaction for
	 * them in practice). Found by ActivityOverlapDetectionServiceIntegrationTest's merge-mode
	 * tests, not by inspection - a plain unit test calling runMerge directly (no enclosing
	 * transaction) can't reproduce this at all. */
	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public MergeResult runMerge(String targetId, String sourceId, List<String> fields, NullPolicy nullPolicy,
			Integer offsetSecondsOverride, boolean hideSource, boolean preview) {
		return runMerge(targetId, sourceId, fields, nullPolicy, offsetSecondsOverride, hideSource, preview,
				MergeCopyMode.OVERWRITE);
	}

	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public MergeResult runMerge(String targetId, String sourceId, List<String> fields, NullPolicy nullPolicy,
			Integer offsetSecondsOverride, boolean hideSource, boolean preview, MergeCopyMode copyMode) {
		return runMerge(targetId, sourceId, fields, nullPolicy, offsetSecondsOverride, hideSource, preview, copyMode,
				null);
	}

	/** Issue #503 (phase 1, {@code sourceKind} added phase 3): {@code copyMode=ATTACH} delegates
	 * to {@link ActivitySourceService} instead of {@link ActivityMergeApplyService} - target's
	 * existing Record rows are never touched, so there's no rollback-signal trick needed for
	 * attach's own preview (see {@link ActivitySourceService#attachStream}'s own Javadoc). Still
	 * runs inside this method's own {@code REQUIRES_NEW} transaction (same reasoning as the class
	 * Javadoc's REQUIRES_NEW note - a caller like {@code ActivityOverlapDetectionService} is
	 * itself transactional). {@code sourceKind} is only meaningful for {@code fields=["heartrate"]}
	 * or {@code ["cadence"]} - ignored for {@code ["power"]}. */
	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public MergeResult runMerge(String targetId, String sourceId, List<String> fields, NullPolicy nullPolicy,
			Integer offsetSecondsOverride, boolean hideSource, boolean preview, MergeCopyMode copyMode,
			String sourceKind) {
		return runMerge(targetId, sourceId, fields, nullPolicy, offsetSecondsOverride, hideSource, preview, copyMode,
				sourceKind, ActivityMergeApplyService.ZeroPolicy.AS_NULL);
	}

	/** zeroPolicy (issue #541) is likewise only meaningful when "power" is one of fields.
	 * Independently {@code @Transactional} - same reasoning as every other overload here. */
	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public MergeResult runMerge(String targetId, String sourceId, List<String> fields, NullPolicy nullPolicy,
			Integer offsetSecondsOverride, boolean hideSource, boolean preview, MergeCopyMode copyMode,
			String sourceKind, ActivityMergeApplyService.ZeroPolicy zeroPolicy) {
		return runMerge(targetId, sourceId, fields, nullPolicy, offsetSecondsOverride, hideSource, preview, copyMode,
				sourceKind, zeroPolicy, ThresholdRebuildMode.INLINE);
	}

	/** {@code thresholdRebuild} chooses when the athlete-wide threshold-ledger/TSS rebuild runs -
	 * see {@link ThresholdRebuildMode}. Every shorter overload passes {@code INLINE}, the
	 * behaviour before this option existed; the REST endpoint and MCP tool pass {@code QUEUE} or
	 * {@code SKIP}. Independently {@code @Transactional}, same as every other overload here. */
	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public MergeResult runMerge(String targetId, String sourceId, List<String> fields, NullPolicy nullPolicy,
			Integer offsetSecondsOverride, boolean hideSource, boolean preview, MergeCopyMode copyMode,
			String sourceKind, ActivityMergeApplyService.ZeroPolicy zeroPolicy, ThresholdRebuildMode thresholdRebuild) {
		if (copyMode == MergeCopyMode.ATTACH) {
			return runAttach(targetId, sourceId, fields, offsetSecondsOverride, hideSource, preview, sourceKind,
					zeroPolicy, thresholdRebuild);
		}
		Activity target = activityRepository.findById(targetId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		Activity source = activityRepository.findById(sourceId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		hideSource = previewHideSource(target, source, hideSource, preview);
		validate(target, source, fields, hideSource);
		lockBeforeWritingIfInline(target, source, fields, hideSource, preview, thresholdRebuild);

		OffsetResolution offset = resolveOffset(target, source, offsetSecondsOverride);
		ActivitySummary before = summarize(target);
		// Snapshot each requested activity-level field's value before applyMergeFields
		// overwrites it - see Merge.previousActivityValues' own Javadoc for why.
		Map<String, Object> previousActivityValues = new LinkedHashMap<>();
		for (String field : fields) {
			if (ActivityMergeApplyService.isActivityLevelField(field)) {
				previousActivityValues.put(field, ActivityMergeApplyService.getActivityFieldValueForSnapshot(target, field));
			}
		}

		Map<String, FieldRewriteCounts> counts = mergeApplyService.applyMergeFields(targetId, sourceId, fields,
				nullPolicy, offset.offsetSeconds(), zeroPolicy);
		// Code review finding on issue #540's own PR: an overwrite merge can rewrite a field out
		// from under an active StreamPatch with no conflict check - see
		// StreamPatchRepository.invalidateActiveForField's own Javadoc. No-op for a field with
		// no active patch, and for any field outside StreamPatch's own valid-fields set.
		for (String field : fields) {
			if (ActivityMergeApplyService.isStreamField(field)) {
				if (field.equals("heartrate")) {
					recordRepository.clearHrExcluded(targetId);
				}
				streamPatchRepository.invalidateActiveForField(targetId, field, Instant.now());
			}
		}

		boolean applyHide = hideSource && !alreadyHiddenUnder(source, target);
		if (applyHide) {
			source.setPrimaryActivity(target);
			activityRepository.save(source);
			activityService.applyDuplicateGearMileageChange(source, false, true);
		}

		// Runs after hiding, not before, so the one post-processing pass (in particular its
		// full-athlete threshold ledger/TSS rebuild) already sees the source excluded as a
		// duplicate when hideSource is set - not a stale view from before the hide took effect.
		// A queued rebuild starts only after this transaction commits, so it sees the hide too.
		RebuildOutcome rebuild = null;
		// Only the fields the merged activities' sports can define - a bike merge can't change
		// run thresholds. The source is included because hiding it removes its own best efforts
		// from its sport's ledger.
		Set<ThresholdField> thresholdFields = EnumSet.noneOf(ThresholdField.class);
		thresholdFields.addAll(ThresholdField.forSport(target.getSport()));
		thresholdFields.addAll(ThresholdField.forSport(source.getSport()));
		Integer rebuildActivityCount = rebuildActivityCount(target, thresholdFields);
		Integer rebuildActivityCountHidingSource = hideSource ? rebuildActivityCount
				: rebuildActivityCountHidingSource(target, source, thresholdFields);
		if (preview) {
			// A preview only needs the target's own re-derived stats for its before/after
			// summary. Running the athlete-wide threshold ledger/TSS rebuild inside it (then
			// rolling it back) made every preview as heavy as a real merge and, since the dialog
			// fires one per field/offset change, held locks on threshold_history that a real
			// Merge click then timed out waiting on.
			postProcessingService.recomputeActivityLevelOnly(targetId);
		}
		else {
			rebuild = recomputeAfterMerge(targetId, thresholdFields, thresholdRebuild);
		}

		Activity reloadedTarget = activityRepository.findById(targetId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		ActivitySummary after = summarize(reloadedTarget);

		if (preview) {
			throw new MergePreviewRollbackSignal(
					new MergeResult(null, offset.offsetSeconds(), offset.score(), counts, before, after, hideSource,
							null, null, null, rebuildActivityCount, rebuildActivityCountHidingSource));
		}

		Merge merge = new Merge();
		merge.setTargetActivity(target);
		merge.setSourceActivity(source);
		merge.setFields(fields);
		merge.setNullPolicy(nullPolicy);
		merge.setOffsetSeconds(offset.offsetSeconds());
		merge.setAlignmentScore(offset.score());
		merge.setFieldCounts(counts);
		merge.setPreviousActivityValues(previousActivityValues);
		merge.setSourceHidden(applyHide);
		merge = mergeRepository.save(merge);

		return new MergeResult(merge.getId(), offset.offsetSeconds(), offset.score(), counts, before, after,
				hideSource, null, rebuild.status(), rebuild.jobId(), rebuildActivityCount,
				rebuildActivityCountHidingSource);
	}

	/** The target's own post-processing plus, per {@code mode}, the athlete-wide rebuild of
	 * {@code thresholdFields} from the target's date: run now, queued for after commit, or
	 * skipped. */
	private RebuildOutcome recomputeAfterMerge(String targetId, Set<ThresholdField> thresholdFields,
			ThresholdRebuildMode mode) {
		if (mode == ThresholdRebuildMode.INLINE) {
			postProcessingService.recomputeAfterMerge(targetId, thresholdFields);
			return new RebuildOutcome(thresholdFields.isEmpty() ? REBUILD_NOT_NEEDED : REBUILD_DONE, null);
		}
		postProcessingService.recomputeAfterMergeWithoutCascade(targetId);
		return queueOrSkipRebuild(targetId, thresholdFields, mode);
	}

	/** How many activities the athlete-wide rebuild of {@code thresholdFields} would re-rate:
	 * every TSS recompute candidate from the target's date (each field's ledger replay walks a
	 * subset of these). Null when there is nothing to rebuild. */
	private Integer rebuildActivityCount(Activity target, Set<ThresholdField> thresholdFields) {
		if (thresholdFields.isEmpty()) {
			return null;
		}
		return Math.toIntExact(activityRepository.countRecomputeCandidatesAfter(target.getAthlete().getId(),
				rebuildFrom(target), powerFallbackBefore(target, thresholdFields)));
	}

	/** The count as it would be with the source hidden too - so the merge dialog can switch its
	 * "N activities affected" with the hide checkbox without re-running the preview (issue #648).
	 * The same query with the source left out, so it can't drift from the count itself. Null when
	 * there is no count, or the source can't be hidden. Mirrors Django's
	 * _rebuild_activity_count_hiding_source. */
	private Integer rebuildActivityCountHidingSource(Activity target, Activity source, Set<ThresholdField> fields) {
		if (fields.isEmpty() || hideRefusal(target, source) != null) {
			return null;
		}
		return Math.toIntExact(activityRepository.countRecomputeCandidatesAfterExcluding(
				target.getAthlete().getId(), rebuildFrom(target), powerFallbackBefore(target, fields), source.getId()));
	}

	private PowerFallback powerFallbackBefore(Activity target, Set<ThresholdField> fields) {
		return activityService.powerFallbackBefore(target.getAthlete(), fields,
				target.getStartDate().atZone(ZoneOffset.UTC).toLocalDate());
	}

	private static Instant rebuildFrom(Activity target) {
		return target.getStartDate().atZone(ZoneOffset.UTC).toLocalDate().atStartOfDay(ZoneOffset.UTC).toInstant();
	}

	private RebuildOutcome queueOrSkipRebuild(String targetId, Set<ThresholdField> thresholdFields,
			ThresholdRebuildMode mode) {
		if (thresholdFields.isEmpty()) {
			return new RebuildOutcome(REBUILD_NOT_NEEDED, null);
		}
		if (mode == ThresholdRebuildMode.SKIP) {
			return new RebuildOutcome(REBUILD_SKIPPED, null);
		}
		Activity target = activityRepository.findById(targetId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		LocalDate fromDate = target.getStartDate().atZone(ZoneOffset.UTC).toLocalDate();
		ThresholdRebuildJob job = thresholdRebuildJobService.queue(target.getAthlete(), target, thresholdFields,
				fromDate);
		return new RebuildOutcome(REBUILD_QUEUED, job.getId());
	}

	/** Issue #501 (phase 3): the target's current active merge, if any - for {@code get_merge}.
	 * Unlike {@link ActivityUnmergeService}'s own undo-time lookup, this never throws on a merge
	 * chain (more than one active merge) - it just reports the most recently applied one, since a
	 * read has no "which one wins" ambiguity to protect against the way an undo does.
	 * {@code @Transactional} keeps the session open for {@code source.getName()} below - see
	 * backend_java/CLAUDE.md's lazy-association gotcha. */
	@Transactional(readOnly = true)
	public MergeRecord getActiveMerge(String targetId) {
		List<Merge> active = activeMergesSorted(targetId);
		return active.isEmpty() ? null : toMergeRecord(active.get(0));
	}

	/** Issue #542: every active merge on {@code targetId}, not just the most recent one {@link
	 * #getActiveMerge} returns - an activity can carry more than one at once, e.g. an OVERWRITE
	 * merge on power and a separate ATTACH merge on heartrate. Most recent first. */
	@Transactional(readOnly = true)
	public List<MergeRecord> listActiveMerges(String targetId) {
		return activeMergesSorted(targetId).stream().map(this::toMergeRecord).toList();
	}

	private List<Merge> activeMergesSorted(String targetId) {
		return mergeRepository.findByTargetActivityId(targetId).stream().filter(m -> m.getUndoneAt() == null)
				.sorted(Comparator.comparing(Merge::getCreatedAt).reversed()).toList();
	}

	private MergeRecord toMergeRecord(Merge merge) {
		Activity source = merge.getSourceActivity();
		return new MergeRecord(merge.getId(), source != null ? source.getId() : null,
				source != null ? source.getName() : null, merge.getFields(), merge.getNullPolicy(),
				merge.getOffsetSeconds(), merge.getAlignmentScore(), merge.getFieldCounts(), merge.isSourceHidden(),
				merge.getCreatedAt(), merge.getCopyMode(),
				merge.getAttachedSource() != null ? merge.getAttachedSource().getId() : null);
	}

	private static final List<String> ATTACHABLE_FIELDS = List.of("power", "heartrate", "cadence");

	private MergeResult runAttach(String targetId, String sourceId, List<String> fields, Integer offsetSecondsOverride,
			boolean hideSource, boolean preview, String sourceKind, ActivityMergeApplyService.ZeroPolicy zeroPolicy,
			ThresholdRebuildMode thresholdRebuild) {
		if (fields.size() != 1 || !ATTACHABLE_FIELDS.contains(fields.get(0))) {
			throw new ValidationException(
					"copyMode=attach only supports a single field of power, heartrate, or cadence.", "fields");
		}
		String field = fields.get(0);
		Activity target = activityRepository.findById(targetId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		Activity source = activityRepository.findById(sourceId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		hideSource = previewHideSource(target, source, hideSource, preview);
		validate(target, source, fields, hideSource);
		lockBeforeWritingIfInline(target, source, fields, hideSource, preview, thresholdRebuild);

		ActivitySummary before = summarize(target);
		boolean inlineRebuild = thresholdRebuild == ThresholdRebuildMode.INLINE;
		// Before the attach and the hide change it.
		boolean alreadyHidden = alreadyHiddenUnder(source, target);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(targetId, sourceId, field,
				offsetSecondsOverride, preview, sourceKind, zeroPolicy, inlineRebuild);

		// What the rebuild covers: every field after an auto-swap - attachStream's own trigger, as
		// its inline recomputeAfterMerge(targetId) does - plus, when the source is hidden, its own
		// sport's fields, since hiding it takes its best efforts out of the ledger (as runMerge
		// does). A preview attaches nothing and hides nothing, so it asks what the real one would.
		boolean swaps = preview ? attach.wouldBecomePrimary() : attach.becamePrimary();
		Set<ThresholdField> swapFields = swaps ? EnumSet.allOf(ThresholdField.class)
				: EnumSet.noneOf(ThresholdField.class);
		Set<ThresholdField> fieldsIfHidden = EnumSet.noneOf(ThresholdField.class);
		fieldsIfHidden.addAll(swapFields);
		if (!alreadyHidden) {
			fieldsIfHidden.addAll(ThresholdField.forSport(source.getSport()));
		}
		Set<ThresholdField> rebuildFields = hideSource ? fieldsIfHidden : swapFields;

		boolean applyHide = !preview && hideSource && !alreadyHidden;
		if (applyHide) {
			source.setPrimaryActivity(target);
			activityRepository.save(source);
			activityService.applyDuplicateGearMileageChange(source, false, true);
		}

		RebuildOutcome rebuild = null;
		if (!preview) {
			if (rebuildFields.isEmpty()) {
				rebuild = new RebuildOutcome(REBUILD_NOT_NEEDED, null);
			}
			else if (inlineRebuild) {
				if (applyHide) {
					// attachStream's inline cascade ran before the hide; the hide's own fields again.
					activityService.recomputeAfterDuplicateChange(target.getAthlete(),
							ThresholdField.forSport(source.getSport()),
							target.getStartDate().atZone(ZoneOffset.UTC).toLocalDate());
				}
				rebuild = new RebuildOutcome(REBUILD_DONE, null);
			}
			else {
				rebuild = queueOrSkipRebuild(targetId, rebuildFields, thresholdRebuild);
			}
		}

		Activity reloadedTarget = activityRepository.findById(targetId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		ActivitySummary after = attach.becamePrimary() ? summarize(reloadedTarget) : before;
		// With the source hidden: the same count query with it left out - computed rather than
		// read back, since a preview never applies the hide.
		Integer countIfHidden = fieldsIfHidden.isEmpty() || (!applyHide && hideRefusal(target, source) != null)
				? null
				: Math.toIntExact(activityRepository.countRecomputeCandidatesAfterExcluding(
						target.getAthlete().getId(), rebuildFrom(reloadedTarget),
						powerFallbackBefore(reloadedTarget, fieldsIfHidden), source.getId()));
		Integer rebuildActivityCount = hideSource ? countIfHidden : rebuildActivityCount(reloadedTarget, swapFields);
		Integer rebuildActivityCountHidingSource = countIfHidden;

		Map<String, FieldRewriteCounts> counts = Map.of(field,
				new FieldRewriteCounts(attach.copied(), 0, attach.nulled(), attach.dropoutsNulled()));

		String mergeId = null;
		if (!preview) {
			// Issue #542: record this attach the same way the overwrite path records its own
			// merge, so getActiveMerge/unmerge/listActiveMerges have something to find - attach
			// previously wrote nothing here, which is exactly why it couldn't be undone.
			Merge merge = new Merge();
			merge.setTargetActivity(target);
			merge.setSourceActivity(source);
			merge.setFields(fields);
			merge.setNullPolicy(null);
			merge.setCopyMode(MergeCopyMode.ATTACH);
			merge.setAttachedSource(sourceRepository.findById(attach.sourceId())
					.orElseThrow(() -> new NotFoundException("No such source.")));
			merge.setDemotedSource(attach.demotedSourceId() == null ? null
					: sourceRepository.findById(attach.demotedSourceId())
							.orElseThrow(() -> new NotFoundException("No such source.")));
			merge.setOffsetSeconds(attach.offsetSeconds());
			merge.setAlignmentScore(attach.alignmentScore());
			merge.setFieldCounts(counts);
			merge.setPreviousActivityValues(Map.of());
			merge.setSourceHidden(applyHide);
			merge = mergeRepository.save(merge);
			mergeId = merge.getId();
		}

		return new MergeResult(mergeId, attach.offsetSeconds(), attach.alignmentScore(), counts, before, after,
				!preview && hideSource, attach.sourceId(), rebuild == null ? null : rebuild.status(),
				rebuild == null ? null : rebuild.jobId(), rebuildActivityCount, rebuildActivityCountHidingSource);
	}
}
