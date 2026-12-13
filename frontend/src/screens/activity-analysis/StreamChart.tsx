import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { extent, max } from "d3-array";
import { scaleLinear } from "d3-scale";
import { area, line } from "d3-shape";
import { getStreams, listStreamPatches } from "../../api/activities";
import type { Activity } from "../../api/types";
import { editorFieldFor, type ChartMetric } from "./chartMetric";
import { EditDataLink } from "./EditDataLink";
import { segmentToX } from "./flaggedRanges";

type Metric = ChartMetric;

const METRICS: { key: Metric; label: string; color: string; unit: string }[] = [
  { key: "power", label: "Power", color: "#2dd4bf", unit: "w" },
  { key: "heartrate", label: "Heart Rate", color: "#e0442e", unit: "bpm" },
  { key: "cadence", label: "Cadence", color: "#3d7fd6", unit: "rpm" },
];

const WIDTH = 900;
const HEIGHT = 230;
const MARGIN = { top: 10, right: 16, bottom: 24, left: 40 };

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
 * the chart cannot age out of sync with what a repair changed underneath it. */
export function StreamChart({ activity }: { activity: Activity }) {
  const [metric, setMetric] = useState<Metric>(activity.avg_power ? "power" : "heartrate");
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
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

  const samples: Sample[] = useMemo(() => {
    if (!data) return [];
    const fields = data.fields;
    const length = fields.time?.length ?? 0;
    const useDistance = activity.has_gps && fields.distance;
    return Array.from({ length }, (_, i) => ({
      t: fields.time![i] ?? 0,
      x: useDistance ? (fields.distance![i] ?? 0) : (fields.time![i] ?? 0),
      power: fields.power?.[i] ?? null,
      heartrate: fields.heartrate?.[i] ?? null,
      cadence: fields.cadence?.[i] ?? null,
      altitude: fields.altitude?.[i] ?? null,
    }));
  }, [data, activity.has_gps]);

  const chart = useMemo(() => {
    if (samples.length === 0) return null;
    const innerWidth = WIDTH - MARGIN.left - MARGIN.right;
    const innerHeight = HEIGHT - MARGIN.top - MARGIN.bottom;

    const [xMin, xMax] = extent(samples, (s) => s.x);
    const x = scaleLinear()
      .domain([xMin ?? 0, xMax ?? 1])
      .range([0, innerWidth]);

    const metricValues = samples.map((s) => s[metric]).filter((v): v is number => v != null);
    const yMax = max(metricValues) ?? 1;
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

    return { innerWidth, innerHeight, x, y, metricLine, elevationArea, ticks: y.ticks(4) };
  }, [samples, metric]);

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

  return (
    <div>
      <div style={{ display: "flex", gap: 6, marginBottom: 10 }}>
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
        <EditDataLink activityId={activity.id} metric={metric} editable={editable} />
      </div>

      <svg
        ref={svgRef}
        width="100%"
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        onMouseMove={handleMouseMove}
        onMouseLeave={() => setHoverIndex(null)}
        role="img"
        aria-label="Activity stream chart"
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

      {hovered && (
        <div style={{ display: "flex", gap: 18, fontSize: 12, color: "var(--ink2)" }}>
          <span>{activity.has_gps ? `${hovered.x.toFixed(1)} km` : `${Math.round(hovered.x)}s`}</span>
          {hovered.power != null && <span>{hovered.power} w</span>}
          {hovered.heartrate != null && <span>{hovered.heartrate} bpm</span>}
          {hovered.cadence != null && <span>{hovered.cadence} rpm</span>}
          {hovered.altitude != null && <span>{Math.round(hovered.altitude)} m</span>}
        </div>
      )}
    </div>
  );
}
