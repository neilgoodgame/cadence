import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { extent, max } from "d3-array";
import { scaleLinear } from "d3-scale";
import { area, line } from "d3-shape";
import { getStreams, listStreamPatches } from "../../api/activities";
import { listZones } from "../../api/athletes";
import { getWorkout } from "../../api/workouts";
import type { Activity, Athlete } from "../../api/types";
import { SegmentedControl } from "../../components/SegmentedControl";
import { powerZoneType } from "../../lib/zones";
import { parseDuration, targetInfo } from "../workouts/workoutTree";
import { editorFieldFor, type ChartMetric } from "./chartMetric";
import { EditDataLink } from "./EditDataLink";
import { segmentToX } from "./flaggedRanges";
import { buildPlanLayout, describeSegment, findPlanSegment, segmentTarget, type PlanReference } from "./planOverlay";

type Metric = ChartMetric;

const METRICS: { key: Metric; label: string; color: string; unit: string }[] = [
  { key: "power", label: "Power", color: "#2dd4bf", unit: "w" },
  { key: "heartrate", label: "Heart Rate", color: "#e0442e", unit: "bpm" },
  { key: "cadence", label: "Cadence", color: "#3d7fd6", unit: "rpm" },
];

const WIDTH = 900;
const HEIGHT = 230;
const MARGIN = { top: 10, right: 16, bottom: 24, left: 40 };

/** Fallback max-HR baseline for %-of-max-HR step targets when the athlete hasn't set one -
 * the same display convention as workoutTree's MAXHR, so a workout's HR targets read the same
 * in the designer and here. NOT the heart_rate ZoneSet reference (that's LTHR). */
const DEFAULT_MAX_HR = 188;

interface Sample {
  t: number;
  x: number;
  power: number | null;
  heartrate: number | null;
  cadence: number | null;
  altitude: number | null;
}

/** The activity page's read-only glance chart (issue #671 PR 5). It shows what *is* - the stream
 * itself and the seconds an applied patch has already rewritten - and no longer paints live
 * detection results or in-review proposals: those belonged to a workbench, and the workbench is
 * the stream editor now. Which keeps this honest: nothing here triggers a check or a write, so
 * the chart cannot age out of sync with what a repair changed underneath it.
 *
 * When the activity is matched to a workout (activity.workout_id) and an athlete is provided, the
 * workout's planned structure is ghosted underneath the actual trace: translucent per-step bands +
 * a target profile in each step's zone color, laid in planned time from recording t=0 so drift
 * shows as horizontal offset. See planOverlay.ts. That overlay needs a time x-axis, so a matched
 * GPS activity defaults to Time and offers a km/time toggle; the plan hides (with a hint) while on
 * the km axis. The repaired-range shading is independent of the plan and draws on either axis. */
export function StreamChart({
  activity,
  athlete,
}: {
  activity: Activity;
  /** Without an athlete there is no plan to resolve (zones/FTP refs hang off it): the ghost
   * overlay and its toggle are simply absent. Callers that chart an athlete's activity pass it. */
  athlete?: Athlete;
}) {
  const [metric, setMetric] = useState<Metric>(activity.avg_power ? "power" : "heartrate");
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  // Matched activities open on the time axis (the plan is time-based); others keep the
  // existing km-when-GPS behaviour.
  const [xMode, setXMode] = useState<"time" | "distance">(activity.workout_id ? "time" : "distance");
  const [planOn, setPlanOn] = useState(activity.workout_id != null && athlete != null);
  const svgRef = useRef<SVGSVGElement>(null);

  const { data } = useQuery({
    queryKey: ["activity-streams-chart", activity.id],
    queryFn: () => getStreams(activity.id, ["time", "power", "heartrate", "cadence", "altitude", "distance"], "medium"),
  });

  // What has already been repaired on this activity, one fetch for all three streams (the same
  // prefix key the writes invalidate, so applying in the editor refreshes this page too).
  const patchesQuery = useQuery({
    queryKey: ["stream-patches", activity.id],
    queryFn: () => listStreamPatches(activity.id),
  });

  // Same query key MatchedWorkoutCard uses, so react-query dedupes to one fetch when both
  // render. The plan is only requested when the overlay is actually on.
  const { data: workout } = useQuery({
    queryKey: ["workout", activity.workout_id],
    queryFn: () => getWorkout(activity.workout_id!),
    enabled: planOn && activity.workout_id != null,
  });
  // Same query key as LapsTab/ZonesTab - activity-date-scoped thresholds, shared cache entry.
  const { data: zones } = useQuery({
    queryKey: ["zones", athlete?.id, activity.id],
    queryFn: () => listZones(athlete!.id, activity.id),
    enabled: planOn && athlete != null && activity.workout_id != null,
  });

  const samples: Sample[] = useMemo(() => {
    if (!data) return [];
    const fields = data.fields;
    const length = fields.time?.length ?? 0;
    const useDistance = activity.has_gps && fields.distance && xMode === "distance";
    return Array.from({ length }, (_, i) => ({
      t: fields.time![i] ?? 0,
      x: useDistance ? (fields.distance![i] ?? 0) : (fields.time![i] ?? 0),
      power: fields.power?.[i] ?? null,
      heartrate: fields.heartrate?.[i] ?? null,
      cadence: fields.cadence?.[i] ?? null,
      altitude: fields.altitude?.[i] ?? null,
    }));
  }, [data, activity.has_gps, xMode]);

  const planRefs = useMemo<PlanReference>(() => {
    if (!athlete) return { powerWatts: null, maxHr: DEFAULT_MAX_HR };
    const zoneRef = zones?.data.find((z) => z.type === powerZoneType(activity.sport))?.reference ?? null;
    const profileFallback = activity.sport === "run" ? athlete.critical_run_power : athlete.ftp;
    return { powerWatts: zoneRef ?? profileFallback ?? null, maxHr: athlete.max_hr ?? DEFAULT_MAX_HR };
  }, [zones, athlete, activity.sport]);

  const axisIsTime = !(activity.has_gps && data?.fields.distance && xMode === "distance");

  const planInfo = useMemo(() => {
    if (!workout || !athlete || !planOn || !axisIsTime) return null;
    const thresholdPace = activity.sport === "run" && athlete.threshold_pace ? parseDuration(athlete.threshold_pace) : null;
    return { name: workout.name, ...buildPlanLayout(workout.steps, workout.sport, thresholdPace) };
  }, [workout, athlete, planOn, axisIsTime, activity.sport]);

  const chart = useMemo(() => {
    if (samples.length === 0) return null;
    const innerWidth = WIDTH - MARGIN.left - MARGIN.right;
    const innerHeight = HEIGHT - MARGIN.top - MARGIN.bottom;

    const [xMin, xMax] = extent(samples, (s) => s.x);
    const x = scaleLinear()
      .domain([xMin ?? 0, xMax ?? 1])
      .range([0, innerWidth]);

    const metricValues = samples.map((s) => s[metric]).filter((v): v is number => v != null);
    // A complete chain only: any untimed step makes the whole placement untrustworthy
    // (see buildPlanLayout), so nothing is drawn rather than bands slid over the wrong time.
    const segs = planInfo && !planInfo.incompleteReason ? planInfo.segments : [];
    // The y-domain grows to fit any planned band top, so an unreached target ("planned 320 W,
    // actual 280 W") stays visible instead of clipping - the mismatch is the whole point.
    const targets = segs.map((seg) => segmentTarget(seg, metric, planRefs)).filter((t) => t != null);
    const yMax = Math.max(max(metricValues) ?? 1, ...targets.map((t) => Math.max(t.start, t.end)), 1);
    const y = scaleLinear().domain([0, yMax * 1.1]).range([innerHeight, 0]);

    const altitudeValues = samples.map((s) => s.altitude).filter((v): v is number => v != null);
    const altMax = max(altitudeValues) ?? 0;
    const altMin = Math.min(0, ...altitudeValues);
    const yAlt = scaleLinear().domain([altMin, Math.max(altMax * 1.3, altMin + 1)]).range([innerHeight, 0]);

    const metricLine = line<Sample>()
      .defined((s) => s[metric] != null)
      .x((s) => x(s.x))
      .y((s) => y(s[metric] as number));

    const elevationArea = area<Sample>()
      .defined((s) => s.altitude != null)
      .x((s) => x(s.x))
      .y0(innerHeight)
      .y1((s) => yAlt(s.altitude as number));

    return { innerWidth, innerHeight, x, y, metricLine, elevationArea, ticks: y.ticks(4), segs };
  }, [samples, metric, planInfo, planRefs]);

  function handleMouseMove(event: React.MouseEvent<SVGSVGElement>) {
    if (!chart || !svgRef.current) return;
    const rect = svgRef.current.getBoundingClientRect();
    const relativeX = ((event.clientX - rect.left) / rect.width) * WIDTH - MARGIN.left;
    const targetX = chart.x.invert(relativeX);
    let closest = 0;
    let closestDist = Infinity;
    samples.forEach((s, i) => {
      const d = Math.abs(s.x - targetX);
      if (d < closestDist) {
        closestDist = d;
        closest = i;
      }
    });
    setHoverIndex(closest);
  }

  if (!chart) {
    return <div style={{ color: "var(--ink3)", fontSize: 13 }}>Loading stream…</div>;
  }

  const activeMetric = METRICS.find((m) => m.key === metric)!;
  // A repair writes the field the metric on screen maps to, so that field's readings are what
  // decide whether an edit is on offer at all.
  const editorField = editorFieldFor(metric);
  const editable = samples.some((sample) => sample[editorField] != null);
  // The seconds a patch has already rewritten on the stream on screen, whatever wrote it (the
  // editor, this page while it had quality cards, or an MCP call). The chart only shows them.
  const repaired = (patchesQuery.data?.data ?? [])
    .filter((patch) => patch.field === metric && patch.undone_at == null)
    .flatMap((patch) => patch.segments);
  const times = samples.map((s) => s.t);
  const xs = samples.map((s) => s.x);
  const hovered = hoverIndex != null ? samples[hoverIndex] : null;
  const planSeg = chart.segs.length > 0 && axisIsTime && hovered ? findPlanSegment(chart.segs, hovered.x) : null;

  const anyTarget = chart.segs.length > 0 && chart.segs.some((s) => segmentTarget(s, metric, planRefs) != null);
  // The targets exist but nothing can convert %-of-threshold into this chart's units.
  const unscalablePctTargets =
    !anyTarget && metric === "power" && planRefs.powerWatts == null && chart.segs.some((s) => s.leaf.target_type === "power" && s.leaf.power_unit === "pct_ftp");

  return (
    <div>
      <div style={{ display: "flex", gap: 6, marginBottom: 10, alignItems: "center" }}>
        {METRICS.map((m) => (
          <button
            key={m.key}
            onClick={() => setMetric(m.key)}
            style={{
              border: "1px solid var(--line)",
              borderRadius: 8,
              padding: "6px 12px",
              fontSize: 13,
              fontWeight: 600,
              background: metric === m.key ? "var(--elev)" : "transparent",
              color: metric === m.key ? "var(--ink)" : "var(--ink3)",
            }}
          >
            {m.label}
          </button>
        ))}
        {/* Issue #671. The editor's way in, and the only thing this chart says about data quality:
            the read-only chart never runs detection, so it has no "N issues found" to advertise. */}
        <span style={{ marginLeft: "auto", display: "flex", gap: 8, alignItems: "center" }}>
          {activity.workout_id && athlete && (
            <button
              onClick={() => setPlanOn((v) => !v)}
              aria-pressed={planOn}
              title="Ghost the matched workout's planned steps and targets under the trace"
              style={{
                border: "1px solid var(--line)",
                borderRadius: 8,
                padding: "5px 10px",
                fontSize: 11.5,
                fontWeight: 600,
                background: planOn ? "var(--elev)" : "transparent",
                color: planOn ? "var(--ink)" : "var(--ink3)",
              }}
            >
              Planned structure
            </button>
          )}
          {activity.has_gps && (
            <SegmentedControl
              size="sm"
              fill={false}
              options={[
                { key: "time", value: "time" as const, label: "Time", title: "Time since start (seconds)" },
                { key: "distance", value: "distance" as const, label: "km" },
              ]}
              value={xMode}
              onChange={setXMode}
            />
          )}
          <EditDataLink activityId={activity.id} metric={metric} editable={editable} />
        </span>
      </div>

      <svg
        ref={svgRef}
        width="100%"
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        onMouseMove={handleMouseMove}
        onMouseLeave={() => setHoverIndex(null)}
        role="img"
        aria-label={chart.segs.length > 0 && planInfo ? `Activity stream chart with planned structure from ${planInfo.name}` : "Activity stream chart"}
      >
        <g transform={`translate(${MARGIN.left},${MARGIN.top})`}>
          {chart.ticks.map((tick) => (
            <g key={tick}>
              <line x1={0} x2={chart.innerWidth} y1={chart.y(tick)} y2={chart.y(tick)} stroke="var(--line)" strokeDasharray="3,3" />
              <text x={-8} y={chart.y(tick)} textAnchor="end" dominantBaseline="middle" fontSize={10} fill="var(--ink3)">
                {tick}
              </text>
            </g>
          ))}

          <path d={chart.elevationArea(samples) ?? ""} fill="var(--line)" opacity={0.5} />

          {chart.segs.map((seg) => {
            const x0 = chart.x(Math.max(seg.t0, 0));
            const x1 = Math.min(chart.x(seg.t1), chart.innerWidth);
            if (x1 - x0 < 1) return null; // sub-pixel step (or entirely past the recording)
            const color = targetInfo(seg.leaf, planRefs.powerWatts).color;
            const target = segmentTarget(seg, metric, planRefs);
            return (
              <g key={seg.key}>
                {/* Full-height phase band + boundary tick: the structure is legible even on
                    metrics (HR, cadence) where most steps carry no target to ghost. */}
                <rect x={x0} y={0} width={x1 - x0} height={chart.innerHeight} fill={color} opacity={0.07} />
                {x1 < chart.innerWidth && (
                  <line x1={x1} x2={x1} y1={0} y2={chart.innerHeight} stroke="var(--line)" opacity={0.6} />
                )}
                {target && (
                  <>
                    {/* Target profile down to the baseline, same read as the workout designer's
                        own chart: top edge = planned intensity, ramping low→high across the
                        step. Flat targets degenerate to a target line. */}
                    <path
                      d={`M${x0},${chart.y(target.start)} L${x1},${chart.y(target.end)} L${x1},${chart.innerHeight} L${x0},${chart.innerHeight} Z`}
                      fill={color}
                      opacity={0.2}
                    />
                    <polyline
                      points={`${x0},${chart.y(target.start)} ${x1},${chart.y(target.end)}`}
                      fill="none"
                      stroke={color}
                      strokeWidth={1.25}
                      opacity={0.85}
                    />
                  </>
                )}
                {x1 - x0 >= 30 && (
                  <text x={x0 + 2} y={9} fontSize={9} fill="var(--ink3)">
                    {seg.label}
                  </text>
                )}
              </g>
            );
          })}

          {repaired.map((segment) => {
            const [from, to] = segmentToX(segment, times, xs).map((v) => chart.x(v));
            return (
              <rect
                key={segment.join("-")}
                data-testid="repaired-range"
                x={from}
                y={0}
                // A repair of a few seconds would otherwise be too thin to see.
                width={Math.max(to - from, 2)}
                height={chart.innerHeight}
                fill="var(--ink3)"
                opacity={0.22}
              />
            );
          })}
          <path d={chart.metricLine(samples) ?? ""} fill="none" stroke={activeMetric.color} strokeWidth={2} />

          {hovered && (
            <g>
              <line x1={chart.x(hovered.x)} x2={chart.x(hovered.x)} y1={0} y2={chart.innerHeight} stroke="var(--ink3)" strokeDasharray="2,2" />
              <circle cx={chart.x(hovered.x)} cy={chart.y((hovered[metric] as number) ?? 0)} r={4} fill={activeMetric.color} />
            </g>
          )}
        </g>
      </svg>

      {repaired.length > 0 && (
        <div style={{ fontSize: 11, color: "var(--ink3)" }}>
          Shaded: repaired by a patch - &quot;Edit data&quot; above opens the stream editor, where a repair can be
          reviewed or undone.
        </div>
      )}

      {planInfo?.incompleteReason && (
        <div style={{ fontSize: 11, color: "var(--ink3)", marginTop: 4 }}>
          Planned structure not drawn: the matched workout ({planInfo.name}) {planInfo.incompleteReason}.
        </div>
      )}
      {chart.segs.length > 0 && (
        <div style={{ fontSize: 11, color: "var(--ink3)", marginTop: 4 }}>
          Planned structure: {planInfo?.name} · drawn in planned time from recording start - horizontal offset from the trace is drift
          {!anyTarget &&
            (unscalablePctTargets
              ? " · targets are %-of-threshold; add your FTP / critical run power in Preferences to draw them"
              : " · no targets defined for this metric")}
        </div>
      )}
      {planOn && activity.workout_id && workout && !planInfo && !axisIsTime && (
        <div style={{ fontSize: 11, color: "var(--ink3)", marginTop: 4 }}>
          The planned structure needs the time axis - switch km → Time to see it.
        </div>
      )}

      {hovered && (
        <div style={{ display: "flex", gap: 18, fontSize: 12, color: "var(--ink2)" }}>
          <span>{activity.has_gps && !axisIsTime ? `${hovered.x.toFixed(1)} km` : `${Math.round(hovered.x)}s`}</span>
          {hovered.power != null && <span>{hovered.power} w</span>}
          {hovered.heartrate != null && <span>{hovered.heartrate} bpm</span>}
          {hovered.cadence != null && <span>{hovered.cadence} rpm</span>}
          {hovered.altitude != null && <span>{Math.round(hovered.altitude)} m</span>}
          {planSeg && <span style={{ color: "var(--ink3)" }}>Plan: {describeSegment(planSeg, planRefs)}</span>}
        </div>
      )}
    </div>
  );
}
