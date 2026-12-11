import { useMemo } from "react";
import { Link, useParams } from "react-router-dom";
import { useQueries, useQuery } from "@tanstack/react-query";
import { getActivity, getStreams } from "../../../api/activities";
import type { Activity } from "../../../api/types";
import { Card } from "../../../components/Card";
import { formatDate, formatDuration } from "../../../lib/format";
import { sportLabel } from "../../../lib/sportColors";
import { MONO } from "./chartTheme";
import { EDITOR_PANEL_FIELDS, EDITOR_STREAM_FIELDS, editorBlocker, parseEditorField, type EditorField } from "./editorModel";
import { StackedStreamChart } from "./StackedStreamChart";
import { buildSeries, valueRange } from "./seriesMath";
import { formatWindow, isFullWindow } from "./timeWindow";
import { useTimeWindow } from "./useTimeWindow";

/** Written as an athlete would say it - "Edit heart rate", the same words the chart's own tabs use -
 * rather than lowercasing the panel label, which reads as "Edit heartrate". */
const FIELD_LABELS: Record<EditorField, string> = { heartrate: "heart rate", power: "power" };

const BACK_LINK_STYLE: React.CSSProperties = { fontSize: 13, color: "var(--ink3)" };

const TOOLBAR_BUTTON_STYLE: React.CSSProperties = {
  border: "1px solid var(--line)",
  borderRadius: 8,
  padding: "7px 12px",
  fontSize: 13,
  fontWeight: 600,
  background: "transparent",
  color: "var(--ink)",
  cursor: "pointer",
};

const TAB_STYLE: React.CSSProperties = {
  borderRadius: 9,
  padding: "8px 14px",
  fontSize: 13,
  fontWeight: 700,
  textDecoration: "none",
};

/** Issue #671. The stream editor's route, reached from the main chart's "Edit data" button.
 *
 * PR 1 was the route and the plumbing; this adds the chart, the zoom window and the crosshair. It
 * is still not an editor: detecting, marking and repairing stretches are the next steps, and the
 * side column they live in with them. */
export function StreamEditorScreen() {
  const { id, field: rawField } = useParams<{ id: string; field: string }>();
  const field = parseEditorField(rawField);

  const activityQuery = useQuery({
    // Same key as ActivityAnalysisScreen's own fetch, so arriving from the chart is free.
    queryKey: ["activity", id],
    queryFn: () => getActivity(id!),
    enabled: !!id && field !== null,
  });
  const activity = activityQuery.data;
  const blocker = activity ? editorBlocker(activity) : null;

  const streamsQuery = useQuery({
    queryKey: ["activity-streams-editor", id],
    queryFn: () => getStreams(id!, [...EDITOR_STREAM_FIELDS], "high"),
    // Neither a field that cannot be repaired nor a multisport session can be edited here, and
    // waiting for the activity means neither fetches about 65,000 numbers to throw them away.
    enabled: !!id && field !== null && activity !== undefined && blocker === null,
  });

  const series = useMemo(() => buildSeries(streamsQuery.data), [streamsQuery.data]);
  const windows = useTimeWindow(series.duration);
  const target = useMemo(() => (field ? valueRange(series[field]) : null), [series, field]);

  if (!id) {
    return <div style={{ color: "var(--ink3)" }}>No activity given.</div>;
  }

  if (field === null) {
    return (
      <Refusal
        backTo={`/activities/${id}`}
        backLabel="Back to the activity"
        title="Nothing to edit here"
        body={`"${rawField}" is not a stream this editor can repair. It opens on /activities/:id/edit/heartrate or /activities/:id/edit/power.`}
      />
    );
  }

  if (activityQuery.isPending) {
    return <div style={{ color: "var(--ink3)" }}>Loading…</div>;
  }

  if (!activity) {
    return (
      <Refusal
        backTo={`/activities/${id}`}
        backLabel="Back to the activity"
        title="Couldn't load this activity"
        body="Its data never arrived, or it belongs to another athlete. Try the activity page again."
      />
    );
  }

  if (blocker === "multisport") {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
        <BackToActivity activity={activity} />
        <Refusal
          title="This session is edited one leg at a time"
          body={`A multisport file is fitted as one piece, so the data-quality checks and a repair both run per leg rather than on the whole session. Open the leg whose ${FIELD_LABELS[field]} looks wrong.`}
        >
          <LegEditorLinks activity={activity} field={field} />
        </Refusal>
      </div>
    );
  }

  if (streamsQuery.isPending) {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
        <BackToActivity activity={activity} />
        <div style={{ color: "var(--ink3)" }}>Loading stream…</div>
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div>
        <BackToActivity activity={activity} />
        <div style={{ display: "flex", alignItems: "center", gap: 14, marginTop: 8, flexWrap: "wrap" }}>
          <h1 style={{ fontSize: 22, fontWeight: 800, letterSpacing: "-0.02em", margin: 0 }}>
            Edit {FIELD_LABELS[field]}
          </h1>
          <FieldTabs activityId={activity.id} field={field} />
        </div>
      </div>

      <Toolbar
        label={`Window ${formatWindow(windows.window)}`}
        canReset={!isFullWindow(windows.window, series.duration)}
        onZoomOut={() => windows.zoom(2)}
        onZoomIn={() => windows.zoom(0.5)}
        onReset={windows.reset}
      />

      {streamsQuery.isError ? (
        <Card>
          <div style={{ fontSize: 13, color: "var(--ink2)" }}>
            Couldn't load the stream for this activity - reload the page to try again.
          </div>
        </Card>
      ) : series.times.length === 0 ? (
        <Card>
          <div style={{ fontSize: 13, color: "var(--ink2)" }}>
            Nothing was recorded for this activity, so there is nothing to look at or repair.
          </div>
        </Card>
      ) : target === null ? (
        <Card>
          <div style={{ fontSize: 13, color: "var(--ink2)" }}>
            This activity recorded no {FIELD_LABELS[field]}, so there is nothing here to repair.
            The other streams are still worth a look if you came from one of them.
          </div>
        </Card>
      ) : (
        <StackedStreamChart series={series} window={windows.window} onWindowChange={windows.set} sport={activity.sport} />
      )}
    </div>
  );
}

function BackToActivity({ activity }: { activity: Activity }) {
  return (
    <Link to={`/activities/${activity.id}`} style={BACK_LINK_STYLE}>
      &larr; {sportLabel(activity.sport)} on {formatDate(activity.start_date, true)}
    </Link>
  );
}

/** Which stream a repair would write. All three panels stay on screen whichever you pick - the
 * point of the editor is reading one against the others. */
function FieldTabs({ activityId, field }: { activityId: string; field: EditorField }) {
  return (
    <div style={{ display: "flex", gap: 8 }}>
      {EDITOR_PANEL_FIELDS.filter((candidate) => candidate !== "cadence").map((candidate) => (
        <Link
          key={candidate}
          to={`/activities/${activityId}/edit/${candidate}`}
          style={{
            ...TAB_STYLE,
            border: `1px solid ${candidate === field ? "var(--ember)" : "var(--line)"}`,
            color: candidate === field ? "var(--ember)" : "var(--ink)",
            background: candidate === field ? "var(--ember-soft)" : "var(--card)",
          }}
        >
          {candidate === "heartrate" ? "Heart rate" : "Power"}
        </Link>
      ))}
    </div>
  );
}

function Toolbar({
  label,
  canReset,
  onZoomOut,
  onZoomIn,
  onReset,
}: {
  label: string;
  canReset: boolean;
  onZoomOut: () => void;
  onZoomIn: () => void;
  onReset: () => void;
}) {
  return (
    <Card style={{ padding: "10px 14px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <button type="button" style={TOOLBAR_BUTTON_STYLE} onClick={onZoomOut} aria-label="Zoom out">
          &minus;
        </button>
        <button type="button" style={TOOLBAR_BUTTON_STYLE} onClick={onZoomIn} aria-label="Zoom in">
          +
        </button>
        <button
          type="button"
          style={{ ...TOOLBAR_BUTTON_STYLE, opacity: canReset ? 1 : 0.4, cursor: canReset ? "pointer" : "default" }}
          onClick={onReset}
          disabled={!canReset}
        >
          Reset zoom
        </button>
        <span
          data-testid="window-readout"
          style={{ fontFamily: MONO, fontSize: 12, color: "var(--ink2)" }}
        >
          {label}
        </span>
        <span style={{ fontSize: 12, color: "var(--ink3)", marginLeft: "auto" }}>
          Scroll or pinch to zoom · drag across the chart to zoom to a span · drag the strip below
          it to pan
        </span>
      </div>
    </Card>
  );
}

/** A refusal, with the way back out - used for every case where the editor has nothing to offer,
 * rather than rendering an empty editor that looks broken. */
function Refusal({
  title,
  body,
  backTo,
  backLabel,
  children,
}: {
  title: string;
  body: string;
  backTo?: string;
  backLabel?: string;
  children?: React.ReactNode;
}) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      {backTo && backLabel && (
        <Link to={backTo} style={BACK_LINK_STYLE}>
          &larr; {backLabel}
        </Link>
      )}
      <Card>
        <div style={{ fontSize: 15, fontWeight: 700, marginBottom: 6 }}>{title}</div>
        <p style={{ fontSize: 13, color: "var(--ink2)", lineHeight: 1.5, margin: 0, maxWidth: 640 }}>{body}</p>
        {children}
      </Card>
    </div>
  );
}

/** The legs of a multisport session, each linking straight into the editor for the field the URL
 * asked for - the "point to each leg" of issue #671's plan. */
function LegEditorLinks({ activity, field }: { activity: Activity; field: EditorField }) {
  const legs = useQueries({
    queries: activity.child_activity_ids.map((legId) => ({
      queryKey: ["activity", legId],
      queryFn: () => getActivity(legId),
    })),
  });

  return (
    <div style={{ display: "flex", flexDirection: "column", marginTop: 14 }}>
      {activity.child_activity_ids.map((legId, i) => {
        const query = legs[i];
        const leg = query?.data;
        const style: React.CSSProperties = {
          display: "flex",
          alignItems: "baseline",
          gap: 12,
          padding: "10px 0",
          borderTop: i > 0 ? "1px solid var(--line)" : "none",
        };
        if (!leg) {
          // A failed fetch is not a slow one. Leaving this on "Loading…" would drop the leg out of
          // the one list that points at it, so the error keeps a way through: the leg's own editor
          // refetches it and reports what it finds there.
          return (
            <div key={legId} style={{ ...style, fontSize: 13, color: "var(--ink3)" }}>
              {query?.isPending ? (
                "Loading…"
              ) : (
                <>
                  Couldn't load this leg.{" "}
                  <Link to={`/activities/${legId}/edit/${field}`} style={{ color: "var(--ember)" }}>
                    Open it anyway &rarr;
                  </Link>
                </>
              )}
            </div>
          );
        }
        return (
          <Link key={legId} to={`/activities/${legId}/edit/${field}`} style={{ ...style, textDecoration: "none", color: "var(--ink)" }}>
            <span style={{ flex: 1, fontSize: 13, color: "var(--ink2)" }}>
              {sportLabel(leg.sport)} · {formatDuration(leg.moving_time)}
              {leg.distance_km > 0 ? ` · ${leg.distance_km.toFixed(1)} km` : ""}
            </span>
            <span style={{ fontSize: 13, color: "var(--ember)" }}>
              Edit {FIELD_LABELS[field]} &rarr;
            </span>
          </Link>
        );
      })}
    </div>
  );
}
