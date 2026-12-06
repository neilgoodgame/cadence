package com.cadence.api.mcp.tools.activities;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityMergeService;
import com.cadence.api.activities.ActivityOverlapService;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.ActivitySourceService;
import com.cadence.api.activities.ActivitySplitsService;
import com.cadence.api.activities.ActivityStreamFlagService;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamCleanService;
import com.cadence.api.activities.ActivityStreamRepairProposalService;
import com.cadence.api.activities.Environment;
import com.cadence.api.activities.LapMapper;
import com.cadence.api.activities.LapRepository;
import com.cadence.api.activities.MergeRule;
import com.cadence.api.activities.MergeRuleService;
import com.cadence.api.activities.TagService;
import com.cadence.api.activities.dto.ActivitySplitsResponse;
import com.cadence.api.activities.dto.LapResponse;
import com.cadence.api.activities.dto.TagResponse;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.mcp.McpCustomSplits;
import com.cadence.api.mcp.dispatch.McpScopes;
import com.cadence.api.mcp.dispatch.McpToolAuthorizer;
import com.cadence.api.mcp.dto.McpActivityDetail;
import com.cadence.api.mcp.dto.McpActivityPage;
import com.cadence.api.mcp.dto.McpActivitySummary;
import com.cadence.api.mcp.dto.McpCustomSplitStepInput;
import com.cadence.api.mcp.dto.McpOverlapPage;
import com.cadence.api.security.AccessGuard;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.springframework.ai.mcp.annotation.McpTool;
import org.springframework.ai.mcp.annotation.McpToolParam;
import org.springframework.stereotype.Component;

/**
 * Calls the exact same {@link ActivityService} + {@link AccessGuard} the REST
 * {@code ActivityController} does - the only new things are the scope check and the trimmed
 * response shapes ({@link McpActivitySummary}/{@link McpActivityDetail}), since
 * {@code ActivityResponse} is too wide (~40 fields) for a tool result.
 */
@Component
public class ActivityReadTools {

	private final ActivityService activityService;
	private final LapRepository lapRepository;
	private final LapMapper lapMapper;
	private final TagService tagService;
	private final ActivitySplitsService splitsService;
	private final ActivityOverlapService overlapService;
	private final ActivityMergeService mergeService;
	private final MergeRuleService mergeRuleService;
	private final ActivitySourceService sourceService;
	private final ActivityStreamFlagService streamFlagService;
	private final ActivityStreamRepairProposalService repairProposalService;
	private final ActivityStreamCleanService streamCleanService;
	private final AccessGuard accessGuard;
	private final McpToolAuthorizer authorizer;

	public ActivityReadTools(ActivityService activityService, LapRepository lapRepository, LapMapper lapMapper,
			TagService tagService, ActivitySplitsService splitsService, ActivityOverlapService overlapService,
			ActivityMergeService mergeService, MergeRuleService mergeRuleService, ActivitySourceService sourceService,
			ActivityStreamFlagService streamFlagService, ActivityStreamRepairProposalService repairProposalService,
			ActivityStreamCleanService streamCleanService,
			AccessGuard accessGuard, McpToolAuthorizer authorizer) {
		this.activityService = activityService;
		this.lapRepository = lapRepository;
		this.lapMapper = lapMapper;
		this.tagService = tagService;
		this.splitsService = splitsService;
		this.overlapService = overlapService;
		this.mergeService = mergeService;
		this.mergeRuleService = mergeRuleService;
		this.sourceService = sourceService;
		this.streamFlagService = streamFlagService;
		this.repairProposalService = repairProposalService;
		this.streamCleanService = streamCleanService;
		this.accessGuard = accessGuard;
		this.authorizer = authorizer;
	}

	@McpTool(name = "list_activities", description = "List the authenticated athlete's activities, "
			+ "most recent first, optionally filtered by sport and/or date range. Returns compact "
			+ "summaries (name, sport, date, duration, distance, avg power/HR, TSS, - when a CORE "
			+ "body-temperature sensor was worn - avg/max heat strain/core temp/skin temp, and - when "
			+ "weigh-ins were recorded - start/end weight and fluids consumed) - use get_activity for "
			+ "the full detail on one activity. `query` also supports filtering on these fields, e.g. "
			+ "\"avg_heat_strain > 5 and date > 2026-06-01\" to find high-heat-strain sessions in a "
			+ "date range. Paginated via next_cursor. `includeDuplicates` (default false) also lists "
			+ "same-ride-twice duplicate copies, which are otherwise hidden entirely (issue #498) - "
			+ "useful for finding a specific duplicate to resolve with mark_duplicate/unmark_duplicate/"
			+ "set_primary, not for everyday browsing.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = false, openWorldHint = false))
	public McpActivityPage listActivities(
			@McpToolParam(description = "Free-text search over activity names", required = false) String query,
			@McpToolParam(description = "Filter to one sport: bike, run, swim, walk, row, multisport, or "
					+ "transition", required = false) String sport,
			@McpToolParam(description = "Only activities on/after this date (YYYY-MM-DD)", required = false) LocalDate after,
			@McpToolParam(description = "Only activities on/before this date (YYYY-MM-DD)", required = false) LocalDate before,
			@McpToolParam(description = "Max results, default 20, capped at 100", required = false) Integer limit,
			@McpToolParam(description = "Pass the previous response's next_cursor to get the next page", required = false) String cursor,
			@McpToolParam(description = "Also list same-ride-twice duplicate copies, which are hidden by "
					+ "default (default false)", required = false) Boolean includeDuplicates) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		int effectiveLimit = Math.max(1, Math.min(limit != null ? limit : 20, 100));
		var page = activityService.list(athleteId, query, parseSport(sport), null, null, after, before, cursor,
				effectiveLimit, null, null, Boolean.TRUE.equals(includeDuplicates));
		return new McpActivityPage(page.hasMore(), page.nextCursor(), page.data().stream().map(McpActivitySummary::from).toList());
	}

	/**
	 * {@code Sport}'s lowercase wire contract ({@code @JsonValue}/{@code @JsonCreator}) isn't
	 * honored by Spring AI's tool-parameter schema generation/binding (confirmed live - it
	 * validates against the raw uppercase enum constant names instead), so enum-typed tool
	 * parameters take a plain String and parse it by hand rather than relying on the framework.
	 */
	private Sport parseSport(String sport) {
		if (sport == null || sport.isBlank()) {
			return null;
		}
		try {
			return Sport.valueOf(sport.trim().toUpperCase());
		} catch (IllegalArgumentException e) {
			throw new ValidationException("sport must be one of: bike, run, swim, walk, row, multisport, transition.", "sport");
		}
	}

	private Environment parseEnvironment(String environment) {
		if (environment == null || environment.isBlank()) {
			return null;
		}
		try {
			return Environment.fromWireValue(environment.trim());
		} catch (IllegalArgumentException e) {
			throw new ValidationException("environment must be one of: outdoor, indoor.", "environment");
		}
	}

	@McpTool(name = "list_overlapping_activities", description = "Issue #498's detection backbone: pairs "
			+ "of the athlete's activities whose recorded intervals intersect - the same ride uploaded "
			+ "twice from two devices (e.g. Zwift + Garmin), but also any genuinely overlapping pair. "
			+ "`anchor`/`other` are an arbitrary pair labelling (see GET /v1/activities/overlaps' own "
			+ "description for exactly how); pass activityId to pin a specific activity as anchor and "
			+ "list only its overlaps (the \"what else overlaps this one\" / merge-candidate use case). "
			+ "otherHas (repeatable: power, heartrate, cadence, core_temp) requires the other side to "
			+ "have all of the given fields. status on each pair is 'unresolved', 'duplicate' (one "
			+ "side's primary_activity_id already points at the other), or 'merged' (reserved for #501, "
			+ "not yet produced). Paginated via next_cursor.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = false, openWorldHint = false))
	public McpOverlapPage listOverlappingActivities(
			@McpToolParam(description = "Only this activity's overlaps", required = false) String activityId,
			@McpToolParam(description = "Filter to one sport: bike, run, swim, walk, row, multisport, or "
					+ "transition", required = false) String sport,
			@McpToolParam(description = "When true, sport only constrains the anchor side, not other", required = false) Boolean crossSport,
			@McpToolParam(description = "Case-insensitive prefix match on the anchor's device, e.g. "
					+ "\"zwift\"", required = false) String device,
			@McpToolParam(description = "Case-insensitive prefix match on the other side's device, e.g. "
					+ "\"garmin\"", required = false) String otherDevice,
			@McpToolParam(description = "outdoor or indoor, applied to both sides", required = false) String environment,
			@McpToolParam(description = "Inclusive lower bound on the anchor's start date (YYYY-MM-DD)", required = false) LocalDate from,
			@McpToolParam(description = "Inclusive upper bound on the anchor's start date (YYYY-MM-DD)", required = false) LocalDate to,
			@McpToolParam(description = "Ignore activities shorter than this on either side", required = false) Integer minDurationSeconds,
			@McpToolParam(description = "Repeatable: power, heartrate, cadence, core_temp - the other side "
					+ "must have all of these", required = false) List<String> otherHas,
			@McpToolParam(description = "Minimum overlap as a % of the shorter activity's duration, default 50", required = false) Double minOverlapPct,
			@McpToolParam(description = "Only pairs whose start times are within this many seconds of each "
					+ "other. No limit by default", required = false) Long maxStartDeltaSeconds,
			@McpToolParam(description = "Include pairs already linked as a duplicate, default false", required = false) Boolean includeResolved,
			@McpToolParam(description = "Max results, default 50, capped at 200", required = false) Integer limit,
			@McpToolParam(description = "Pass the previous response's next_cursor to get the next page", required = false) String cursor) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		int effectiveLimit = Math.max(1, Math.min(limit != null ? limit : 50, 200));
		var page = overlapService.findOverlaps(athleteId, activityId, parseSport(sport),
				crossSport != null && crossSport, device, otherDevice, parseEnvironment(environment), from, to,
				minDurationSeconds, otherHas != null ? otherHas : List.of(), minOverlapPct, maxStartDeltaSeconds,
				includeResolved != null && includeResolved, cursor, effectiveLimit);
		return new McpOverlapPage(page.hasMore(), page.nextCursor(), page.data());
	}

	@McpTool(name = "get_activity", description = "Get full detail on a single activity by id "
			+ "(from list_activities' results) - name, sport, duration, distance, power/HR/TSS, "
			+ "elevation, calories, training effect, tags, linked workout/gear ids, average "
			+ "air temperature/humidity (device-reported ambient conditions - present for indoor "
			+ "rides too, from a smart trainer's onboard sensor, not just outdoor weather), - when a "
			+ "CORE body-temperature sensor was worn - avg/max heat strain/core temp/skin temp, and - "
			+ "when weigh-ins were recorded - start/end weight (kg) and fluids consumed (ml). Sweat "
			+ "rate isn't stored directly - compute it as ((startWeightKg - endWeightKg) + fluidsMl / "
			+ "1000) / (movingTime / 3600) L/h.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public McpActivityDetail getActivity(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return McpActivityDetail.from(activityService.toResponse(activity));
	}

	@McpTool(name = "get_merge", description = "Issue #501: the merge record for activityId's "
			+ "currently active merge (from merge_activities), if any - which activity it was "
			+ "merged from, the fields copied, the null policy, the offset/alignment score used, "
			+ "per-field copied/kept_original/nulled counts, whether the source was hidden, and "
			+ "when it happened. Returns null if activityId has no active merge (never merged, or "
			+ "its merge was already undone). sourceId/sourceName are null if the source activity "
			+ "has since been deleted outright.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ActivityMergeService.MergeRecord getMerge(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return mergeService.getActiveMerge(activityId);
	}

	@McpTool(name = "list_merges", description = "Issue #542: every active merge on activityId, "
			+ "not just the most recent one get_merge returns - an activity can carry more than "
			+ "one at once, e.g. an \"overwrite\" merge on power and a separate \"attach\" merge "
			+ "on heartrate. Most recent first. Pass a specific mergeId from here to "
			+ "unmerge_activity to choose which one to undo when there's more than one.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public List<ActivityMergeService.MergeRecord> listMerges(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return mergeService.listActiveMerges(activityId);
	}

	@McpTool(name = "list_activity_sources", description = "Issue #503 (phases 1-3): every "
			+ "non-primary stream kept alongside activityId - power, heartrate, or cadence - e.g. a "
			+ "Garmin/pedal power recording attached onto a Zwift ride without overwriting the Zwift "
			+ "copy (merge_activities' attach copy mode). The activity's own current primary stream "
			+ "is never listed here - it's whatever's already on the activity itself (get_activity); "
			+ "isPrimary on a listed source instead tells you whether that source matches the "
			+ "current primary (by device classification for a bike power source, by its own "
			+ "sourceKind tag for heartrate/cadence/run-power sources), i.e. whether "
			+ "set_primary_source has nothing to do for it. Returns an empty list if nothing has "
			+ "ever been attached or swapped for this activity.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public List<ActivitySourceService.SourceSummary> listActivitySources(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return sourceService.listSources(activityId);
	}

	@McpTool(name = "compare_streams", description = "Issue #503 (phase 4): agreement statistics "
			+ "between two of activityId's stored streams for field - bias (mean of b minus a), "
			+ "MAE, RMSE, Pearson r, Bland-Altman limits of agreement, percent of seconds within a "
			+ "tolerance (5bpm for heartrate, 3% of a's value otherwise), a residual lag from "
			+ "cross-correlation (e.g. wrist heartrate trailing a chest strap by a few seconds), "
			+ "and - for field=power only - a fitted scale+offset between the two meters plus the "
			+ "ratio of their means (the drivetrain-loss estimate). sourceA/sourceB each accept "
			+ "either \"primary\" (the activity's current live stream) or a real source id from "
			+ "list_activity_sources. zoneBreakdown (default false) adds a per-zone bias/MAE/RMSE "
			+ "breakdown, bucketed by source A's own value against the athlete's zone boundaries - "
			+ "not supported for field=cadence, which has no zone type.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ActivitySourceService.CompareStreamsResult compareStreams(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId,
			@McpToolParam(description = "'power', 'heartrate', or 'cadence'.", required = true) String field,
			@McpToolParam(description = "\"primary\" or a source id from list_activity_sources.",
					required = true) String sourceA,
			@McpToolParam(description = "\"primary\" or a source id from list_activity_sources; must differ from "
					+ "sourceA.", required = true) String sourceB,
			@McpToolParam(description = "Include a per-zone agreement breakdown. Not supported for "
					+ "field=cadence.", required = false) Boolean zoneBreakdown,
			@McpToolParam(description = "field=power only: exclude confirmed power-meter dropout seconds from "
					+ "the agreement numbers. Defaults to true.", required = false) Boolean excludeDropouts) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return sourceService.compareStreams(activityId, field, sourceA, sourceB,
				zoneBreakdown != null && zoneBreakdown, excludeDropouts == null || excludeDropouts);
	}

	@McpTool(name = "detect_stream_flags", description = "Issues #540/#636: detects bad stretches "
			+ "in one of activityId's streams - read-only, always recomputed fresh, never persisted. "
			+ "kind: CONTACT_LOSS (power/heartrate/cadence) - power dropouts, or "
			+ "physiologically-impossible HR/cadence jumps; needs reference to confirm anything. "
			+ "CADENCE_LOCK (heartrate) - HR within toleranceBpm (default 5) of step rate (cadence x2, "
			+ "or x1 for devices that report steps/min) for lockMinDurationS (default 60) or longer, "
			+ "bridging gaps of up to lockMaxGapS (default 10) off-lock or missing-HR seconds; "
			+ "each segment's multiplier says which. Runs and walks only; otherwise listed in skipped. HR_MODEL (heartrate, needs power) - HR modelled "
			+ "as a + b x power smoothed over tauS (default 45) + drift, fitted on this activity's "
			+ "trusted seconds (or the athlete's recent same-sport activities); flags HR more than "
			+ "residualBpm (default 15) from the prediction for modelMinDurationS (default 30) or "
			+ "longer, bridging gaps of up to modelMaxGapS (default 10). The fit is returned as model. SPIKE (heartrate/power) - short glitches: "
			+ "Hampel filter (windowS default 21, nSigma default 3) plus, for heartrate, a "
			+ "jump-and-back rate limit (maxRateBpmPerS default 4.5). ALL - every kind that applies "
			+ "to field, merged; each segment lists its kinds. A spike within spikeAdjacentS "
			+ "(default 10) of a CADENCE_LOCK/HR_MODEL segment widens that segment instead of being "
			+ "listed on its own. Kinds that couldn't run are listed in skipped. HR_MODEL is skipped on multisport sessions; run it on the legs. CADENCE_LOCK, HR_MODEL and SPIKE need no reference. When reference "
			+ "(\"primary\" or a source id from list_activity_sources) is given, segments it "
			+ "disagrees with are reference_confirmed and segments it agrees with are dropped. "
			+ "Don't treat an unconfirmed segment the same as a confirmed one. Omitted thresholds "
			+ "use the defaults; the response's params echoes the values used.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ActivityStreamFlagService.StreamFlagsResult detectStreamFlags(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId,
			@McpToolParam(description = "'power', 'heartrate', or 'cadence' - see kind for which each kind "
					+ "supports.", required = true) String field,
			@McpToolParam(description = "'contact_loss', 'cadence_lock', 'hr_model', 'spike' or 'all'.",
					required = true) Kind kind,
			@McpToolParam(description = "\"primary\" or a source id from list_activity_sources - the "
					+ "corroborating stream. Omitting it is allowed but yields weaker (or no) confirmation.",
					required = false) String reference,
			@McpToolParam(description = "cadence_lock: max |HR - step rate| in bpm (default 5).",
					required = false) Double toleranceBpm,
			@McpToolParam(description = "cadence_lock: minimum lock length in seconds (default 60).",
					required = false) Integer lockMinDurationS,
			@McpToolParam(description = "hr_model: power smoothing time constant in seconds (default 45).",
					required = false) Integer tauS,
			@McpToolParam(description = "hr_model: bpm from the prediction that counts as wrong (default 15).",
					required = false) Double residualBpm,
			@McpToolParam(description = "hr_model: minimum flagged stretch in seconds (default 30).",
					required = false) Integer modelMinDurationS,
			@McpToolParam(description = "spike: Hampel window in seconds, odd (default 21).",
					required = false) Integer windowS,
			@McpToolParam(description = "spike: Hampel threshold in robust standard deviations (default 3).",
					required = false) Double nSigma,
			@McpToolParam(description = "spike (heartrate): fastest plausible HR change in bpm/s (default 4.5).",
					required = false) Double maxRateBpmPerS,
			@McpToolParam(description = "cadence_lock: off-lock or missing-HR seconds bridged inside one lock "
					+ "(default 10; 0 = strict).", required = false) Integer lockMaxGapS,
			@McpToolParam(description = "hr_model: in-model or missing-HR seconds bridged inside one flagged "
					+ "stretch (default 10; 0 = strict).", required = false) Integer modelMaxGapS,
			@McpToolParam(description = "all: a spike within this many seconds of a cadence_lock/hr_model "
					+ "segment widens it instead of being listed separately (default 10).",
					required = false) Integer spikeAdjacentS) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		ActivityStreamFlagService.FlagParams params = ActivityStreamFlagService.FlagParams.of(toleranceBpm,
				lockMinDurationS, tauS, residualBpm, modelMinDurationS, windowS, nSigma, maxRateBpmPerS, lockMaxGapS,
				modelMaxGapS, spikeAdjacentS);
		return streamFlagService.detectStreamFlags(activityId, field, kind, reference, params);
	}

	// propose_stream_repair keeps every second of a stretch up to this long, then every Nth one -
	// the same 15 s thinning get_activity_stream_summary applies.
	private static final int PROPOSAL_DOWNSAMPLE_OVER_S = 120;
	private static final int PROPOSAL_DOWNSAMPLE_STEP_S = 15;

	@McpTool(name = "propose_stream_repair", description = "Issue #636 (part 2): proposes replacement "
			+ "values for bad stretches of activityId's heartrate or power - read-only, nothing is "
			+ "changed. segments is \"flagged\" (runs detect_stream_flags now with kind, required in "
			+ "that case, and the threshold params) or explicit [startT, endT] pairs. method: "
			+ "\"interpolate\" draws a straight line between the trusted values just outside each "
			+ "end; \"model\" fills heartrate from the power-to-HR model, shifted to meet those "
			+ "values; \"auto\" (default) interpolates stretches shorter than interpolateMaxS "
			+ "(default 30) and uses the model for longer ones, falling back to interpolation "
			+ "(fallback says why) when there is no usable model. power supports interpolation only. "
			+ "Each segment returns original and proposed per second, the anchors used, and the mean "
			+ "and largest change; t, original and proposed are downsampled to every 15th second for "
			+ "a segment over 120 s, but stats always use every second. This only proposes - it does "
			+ "not apply anything.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ActivityStreamRepairProposalService.RepairProposal proposeStreamRepair(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId,
			@McpToolParam(description = "'heartrate' or 'power'.", required = true) String field,
			@McpToolParam(description = "\"flagged\", or a list of [startT, endT] inclusive pairs.",
					required = true) Object segments,
			@McpToolParam(description = "Required when segments is \"flagged\": 'contact_loss', "
					+ "'cadence_lock', 'hr_model', 'spike' or 'all'.", required = false) Kind kind,
			@McpToolParam(description = "'auto' (default), 'interpolate' or 'model'.",
					required = false) String method,
			@McpToolParam(description = "auto: stretches shorter than this many seconds are "
					+ "interpolated (default 30).", required = false) Integer interpolateMaxS,
			@McpToolParam(description = "flagged detection, cadence_lock: max |HR - step rate| in bpm "
					+ "(default 5).", required = false) Double toleranceBpm,
			@McpToolParam(description = "flagged detection, cadence_lock: minimum lock length in seconds "
					+ "(default 60).", required = false) Integer lockMinDurationS,
			@McpToolParam(description = "flagged detection, hr_model: power smoothing time constant in "
					+ "seconds (default 45).", required = false) Integer tauS,
			@McpToolParam(description = "flagged detection, hr_model: bpm from the prediction that "
					+ "counts as wrong (default 15).", required = false) Double residualBpm,
			@McpToolParam(description = "flagged detection, hr_model: minimum flagged stretch in "
					+ "seconds (default 30).", required = false) Integer modelMinDurationS,
			@McpToolParam(description = "flagged detection, spike: Hampel window in seconds (default "
					+ "21).", required = false) Integer windowS,
			@McpToolParam(description = "flagged detection, spike: Hampel threshold in robust sigmas "
					+ "(default 3).", required = false) Double nSigma,
			@McpToolParam(description = "flagged detection, spike: max HR rate in bpm/s (default 4.5).",
					required = false) Double maxRateBpmPerS,
			@McpToolParam(description = "flagged detection, cadence_lock: off-lock or missing-HR seconds "
					+ "bridged inside one lock (default 10).", required = false) Integer lockMaxGapS,
			@McpToolParam(description = "flagged detection, hr_model: in-model or missing-HR seconds "
					+ "bridged inside one flagged stretch (default 10).", required = false) Integer modelMaxGapS,
			@McpToolParam(description = "flagged detection, all: a spike within this many seconds of a "
					+ "lock/model segment widens it (default 10).", required = false) Integer spikeAdjacentS) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		Map<String, Number> params = new java.util.HashMap<>();
		putIfPresent(params, "tolerance_bpm", toleranceBpm);
		putIfPresent(params, "lock_min_duration_s", lockMinDurationS);
		putIfPresent(params, "tau_s", tauS);
		putIfPresent(params, "residual_bpm", residualBpm);
		putIfPresent(params, "model_min_duration_s", modelMinDurationS);
		putIfPresent(params, "window_s", windowS);
		putIfPresent(params, "n_sigma", nSigma);
		putIfPresent(params, "max_rate_bpm_per_s", maxRateBpmPerS);
		putIfPresent(params, "lock_max_gap_s", lockMaxGapS);
		putIfPresent(params, "model_max_gap_s", modelMaxGapS);
		putIfPresent(params, "spike_adjacent_s", spikeAdjacentS);
		ActivityStreamRepairProposalService.RepairProposal proposal = repairProposalService.propose(activityId, field,
				segments, kind, params, method, interpolateMaxS);
		List<com.cadence.api.activities.calc.StreamRepair.SegmentProposal> thinned = proposal.segments().stream()
				.map(s -> s.t().size() > PROPOSAL_DOWNSAMPLE_OVER_S
						? new com.cadence.api.activities.calc.StreamRepair.SegmentProposal(s.startT(), s.endT(),
								s.methodUsed(), s.fallback(), s.anchors(), everyNth(s.t()), everyNth(s.original()),
								everyNth(s.proposed()), s.stats())
						: s)
				.toList();
		return new ActivityStreamRepairProposalService.RepairProposal(proposal.field(), proposal.method(),
				proposal.model(), thinned);
	}

	@McpTool(name = "list_stream_patches", description = "Issue #636 (part 3): every stream patch on "
			+ "activityId (newest first), applied or already undone - id, field, mode (\"from_source\", "
			+ "\"interpolate\" or \"model\"), segments, createdAt and undoneAt (null while applied). Use it "
			+ "to find a patchId for unpatch_stream, or to check what a repair left in place.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public Map<String, Object> listStreamPatches(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId,
			@McpToolParam(description = "Only patches of this field: 'heartrate', 'power' or 'cadence'.",
					required = false) String field) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return Map.of("object", "list", "data", streamCleanService.listPatches(activityId, field));
	}

	private static void putIfPresent(Map<String, Number> params, String key, Number value) {
		if (value != null) {
			params.put(key, value);
		}
	}

	private static <T> List<T> everyNth(List<T> values) {
		List<T> out = new ArrayList<>();
		for (int i = 0; i < values.size(); i += PROPOSAL_DOWNSAMPLE_STEP_S) {
			out.add(values.get(i));
		}
		return out;
	}

	@McpTool(name = "get_merge_rules", description = "Issue #501 (phase 4): the automatic-merge "
			+ "rule that would currently apply to each sport, whether saved (set_merge_rule) or "
			+ "built-in default (bike only: target device:zwift, source device:garmin, fields "
			+ "[power], keep_original) - a sport with neither is omitted entirely, meaning "
			+ "automatic merging simply doesn't apply to it; an unresolved pair of that sport is "
			+ "always left flagged for manual review.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public Map<String, Object> getMergeRules() {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		List<Map<String, Object>> data = new ArrayList<>();
		for (Sport sport : Sport.values()) {
			if (sport == Sport.MULTISPORT || sport == Sport.TRANSITION) {
				continue;
			}
			MergeRuleService.ResolvedRule resolved = mergeRuleService.resolve(athleteId, sport);
			if (resolved != null) {
				data.add(ActivityWriteTools.mergeRuleResponse(sport, resolved));
			}
		}
		return Map.of("data", data);
	}

	@McpTool(name = "get_activity_laps", description = "Get the lap/interval splits recorded "
			+ "during an activity (index, duration, distance, avg HR/power per lap) - useful for "
			+ "interval workouts where the athlete lapped each rep.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public List<LapResponse> getActivityLaps(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		// Fetch-joins workoutStep - open-in-view is off, and lapMapper reads workoutStep's fields
		// (kind/targetType/.../powerUnit), which would otherwise throw LazyInitializationException
		// once this method's implicit transaction closes. See LapController.listLaps for the same
		// fix.
		return lapRepository.findByActivityIdOrderByIndexFetchWorkoutStep(activityId).stream().map(lapMapper::toResponse)
				.toList();
	}

	@McpTool(name = "get_activity_custom_splits", description = "Get splits for an activity from "
			+ "your own list of steps instead of a fixed distance - e.g. \"the first mile, then "
			+ "every 2km after that\", or steps that mirror a workout's own structure. Each step "
			+ "is either end_type=time (duration_s seconds) or end_type=distance (distance a "
			+ "number with a unit, e.g. \"1mi\"/\"2km\"/\"800m\") - add a label to name one (e.g. "
			+ "\"Mile 1\"). Steps are consumed in order from the start of the recording, each "
			+ "picking up where the previous one left off, so they can never overlap or be out of "
			+ "order - a step with no recording left to consume (the activity ended early) is "
			+ "just dropped, and any recording left over after the last step becomes one "
			+ "unlabeled trailing split. No goal/target to compare against here - see "
			+ "get_race_custom_splits for a goal race's own delta.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ActivitySplitsResponse getActivityCustomSplits(
			@McpToolParam(description = "The activity id, e.g. act_xxxxxxxxxxxx", required = true) String activityId,
			@McpToolParam(description = "The list of steps", required = true) List<McpCustomSplitStepInput> steps) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		Activity activity = activityService.getActivity(activityId);
		accessGuard.requireRead(activity.getAthlete().getId());
		return splitsService.customSplits(activity, McpCustomSplits.convert(steps));
	}

	@McpTool(name = "list_tags", description = "List the authenticated athlete's tags with how "
			+ "many activities and workouts carry each one combined, most used first - use this "
			+ "to find a tag's exact name before renaming or deleting it.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public List<TagResponse> listTags() {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		return tagService.listTagsWithCounts(athleteId);
	}
}
