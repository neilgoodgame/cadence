import type { CSSProperties, ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { useQueries, useQuery } from "@tanstack/react-query";
import { getActivity, getStreams } from "../../../api/activities";
import type { Activity } from "../../../api/types";
import { Card } from "../../../components/Card";
import { formatDuration } from "../../../lib/format";
import { sportColor, sportLabel } from "../../../lib/sportColors";
import {
  EDITOR_PANEL_FIELDS,
  EDITOR_STREAM_FIELDS,
  editorBlocker,
  parseEditorField,
  summarizeStream,
  type EditorField,
  type EditorPanelField,
} from "./editorModel";

const PANEL_LABELS: Record<EditorPanelField, string> = {
  heartrate: "Heart rate",
  power: "Power",
  cadence: "Cadence",
};

const PANEL_UNITS: Record<EditorPanelField, string> = { heartrate: "bpm", power: "W", cadence: "rpm" };

/** Written as an athlete would say it - "Edit heart rate", the same words the chart's own tabs use -
 * rather than lowercasing the panel label, which reads as "Edit heartrate". */
const FIELD_LABELS: Record<EditorField, string> = { heartrate: "heart rate", power: "power" };

const BACK_LINK_STYLE: CSSProperties = { fontSize: 13, color: "var(--ink3)" };

const CHIP_STYLE: CSSProperties = {
  fontSize: 10,
  fontWeight: 600,
  padding: "1px 6px",
  borderRadius: 999,
  border: "1px solid var(--line)",
  color: "var(--ink2)",
};

const ROW_STYLE: CSSProperties = {
  display: "flex",
  alignItems: "baseline",
  gap: 12,
  padding: "10px 0",
};

/** Issue #671. The stream editor's route, reached from the main chart's "Edit data" button.
 *
 * This first step is the route and the page's plumbing only: it resolves `:field`, loads the
 * activity and its full-resolution streams, refuses the cases where there is nothing to repair
 * (see editorModel's `editorBlocker` and `EDITOR_FIELDS`), and gives the chart, zoom and repair
 * tools of the later steps somewhere to live. */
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
    // Don't fetch a full-resolution stream - about 21,600 samples per series on a 6 h ride - to
    // throw it away: neither a field that can't be repaired nor a multisport session can edit.
    // Waiting for the activity also keeps this off the critical path when it does refuse.
    enabled: !!id && field !== null && activity !== undefined && blocker === null,
  });

  // Neither query can run without an :id and a repairable :field, so say so and point back
  // rather than sitting on a loader that will never resolve.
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

  const target = summarizeStream(streamsQuery.data, field);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      <div>
        <BackToActivity activity={activity} />
        <h1 style={{ fontSize: 22, fontWeight: 800, letterSpacing: "-0.02em", margin: "8px 0 0" }}>
          Edit {FIELD_LABELS[field]}
        </h1>
        <p style={{ fontSize: 13, color: "var(--ink2)", marginTop: 6, maxWidth: 720, lineHeight: 1.5 }}>
          One reading per second of the recording, on one time axis shared by all three panels. The
          stream named in the address is what a repair writes; the other two are context - a flat
          cadence line only reads as a lock when you can see the heart rate it moved with.
        </p>
      </div>

      <Card style={{ padding: "18px 24px" }}>
        {streamsQuery.isError ? (
          <div style={{ fontSize: 13, color: "var(--ink3)" }}>
            Couldn't load the stream for this activity - reload the page to try again.
          </div>
        ) : (
          <>
            <div style={{ fontSize: 12, fontWeight: 600, color: "var(--ink3)", marginBottom: 4 }}>
              Loaded at full resolution
            </div>

            {EDITOR_PANEL_FIELDS.map((panel, i) => {
              const summary = summarizeStream(streamsQuery.data, panel);
              return (
                <div
                  key={panel}
                  style={{ ...ROW_STYLE, borderTop: i > 0 ? "1px solid var(--line)" : "none" }}
                >
                  <span style={{ fontSize: 13, fontWeight: 600, width: 96, color: "var(--ink)" }}>
                    {PANEL_LABELS[panel]}
                  </span>
                  <span className="mono" style={{ fontSize: 12, color: "var(--ink3)", flex: 1 }}>
                    {summary.range
                      ? `${summary.points} readings · ${summary.range[0]}–${summary.range[1]} ${PANEL_UNITS[panel]}`
                      : "no readings"}
                  </span>
                  {panel === field && <span style={CHIP_STYLE}>repair target</span>}
                </div>
              );
            })}

            <div style={{ fontSize: 12, color: "var(--ink3)", marginTop: 12 }}>
              Counted from the per-second stream, not the 5-second view the main chart plots.
              Nothing on this page edits it yet: the panels, zoom and repair tools are the next
              steps of the stream editor.
            </div>

            {target.points === 0 && (
              <div style={{ fontSize: 12, color: "var(--ember)", marginTop: 10 }}>
                This activity recorded no {FIELD_LABELS[field]}, so there is nothing here to repair.
              </div>
            )}
          </>
        )}
      </Card>
    </div>
  );
}

function BackToActivity({ activity }: { activity: Activity }) {
  return (
    <Link to={`/activities/${activity.id}`} style={BACK_LINK_STYLE}>
      &larr; Back to {activity.name}
    </Link>
  );
}

/** A refusal, with the way back out. Used for every case where the editor has nothing to offer,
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
  children?: ReactNode;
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
        <p style={{ fontSize: 13, color: "var(--ink2)", lineHeight: 1.5, margin: 0, maxWidth: 640 }}>
          {body}
        </p>
        {children}
      </Card>
    </div>
  );
}

/** The legs of a multisport session, each one linking straight into the editor for the field the
 * URL asked for - the "point to each leg" of issue #671's plan. Fetched with the same
 * `["activity", id]` key the session page already fills for its own legs card. */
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
        if (!leg) {
          // A failed fetch is not a slow one. Leaving this on "Loading…" would drop the leg out of
          // the one list that points at it, so the error keeps a way through: the leg's own editor
          // refetches it and reports what it finds there.
          return (
            <div key={legId} style={{ ...ROW_STYLE, borderTop: i > 0 ? "1px solid var(--line)" : "none", fontSize: 13, color: "var(--ink3)" }}>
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
          <Link
            key={legId}
            to={`/activities/${legId}/edit/${field}`}
            style={{
              ...ROW_STYLE,
              borderTop: i > 0 ? "1px solid var(--line)" : "none",
              textDecoration: "none",
              color: "var(--ink)",
            }}
          >
            <span
              style={{
                fontSize: 11,
                fontWeight: 600,
                padding: "2px 8px",
                borderRadius: 20,
                background: sportColor(leg.sport),
                color: "#fff",
                width: 70,
                textAlign: "center",
              }}
            >
              {sportLabel(leg.sport)}
            </span>
            <span style={{ flex: 1, fontSize: 13, color: "var(--ink2)" }}>
              {formatDuration(leg.moving_time)}
              {leg.distance_km > 0 ? ` · ${leg.distance_km.toFixed(1)} km` : ""}
            </span>
            <span className="mono" style={{ fontSize: 13, color: "var(--ember)" }}>
              Edit {FIELD_LABELS[field]} &rarr;
            </span>
          </Link>
        );
      })}
    </div>
  );
}
