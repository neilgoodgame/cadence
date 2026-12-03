import { useCallback, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getActivity } from "../api/activities";
import type { RepairProposalSegment } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { SECTION_SPORTS } from "../lib/courseSections";
import { ActivityBestEffortsCard } from "./activity-analysis/ActivityBestEffortsCard";
import { ActivitySectionsCard } from "./activity-analysis/ActivitySectionsCard";
import { CommentsSection } from "./activity-analysis/CommentsSection";
import { CurvesTab } from "./activity-analysis/CurvesTab";
import { DuplicateBanner, DuplicatesCard } from "./activity-analysis/DuplicatesCard";
import type { FlaggedSegments, ProposedSegments } from "./activity-analysis/flaggedRanges";
import { Header } from "./activity-analysis/Header";
import { HydrationBlock } from "./activity-analysis/HydrationBlock";
import { LapsTab } from "./activity-analysis/LapsTab";
import { MatchedWorkoutCard } from "./activity-analysis/MatchedWorkoutCard";
import { MultisportLegs } from "./activity-analysis/MultisportLegs";
import { MultisportStreamChart } from "./activity-analysis/MultisportStreamChart";
import { ActivityRouteMap } from "./activity-analysis/RouteMap";
import { SourcesTab } from "./activity-analysis/SourcesTab";
import { StatRow } from "./activity-analysis/StatRow";
import { StatsTab } from "./activity-analysis/StatsTab";
import { StreamChart } from "./activity-analysis/StreamChart";
import { ThresholdExclusionControl } from "./activity-analysis/ThresholdExclusionControl";
import { ThresholdHistoryIndicator } from "./activity-analysis/ThresholdHistoryIndicator";
import { ZonesTab } from "./activity-analysis/ZonesTab";

type Tab = "stats" | "laps" | "zones" | "curves" | "sources";
const TABS: { key: Tab; label: string }[] = [
  { key: "stats", label: "Stats" },
  { key: "laps", label: "Laps" },
  { key: "zones", label: "Zones" },
  { key: "curves", label: "Curves" },
  { key: "sources", label: "Sources" },
];

export function ActivityAnalysisScreen() {
  const { id } = useParams<{ id: string }>();
  const { user } = useAuth();
  const [tab, setTab] = useState<Tab>("stats");
  // What the Sources tab's data-quality cards currently flag, for shading on the stream chart.
  // Tagged with its activity so another activity's chart never shows it.
  const [flagged, setFlagged] = useState<{ id?: string; segments: FlaggedSegments }>({ segments: {} });
  const [proposed, setProposed] = useState<{ id?: string; segments: ProposedSegments }>({ segments: {} });
  const onProposed = useCallback(
    (field: keyof ProposedSegments, segments: RepairProposalSegment[]) =>
      setProposed((prev) => ({ id, segments: { ...(prev.id === id ? prev.segments : {}), [field]: segments } })),
    [id],
  );
  const onFlagged = useCallback(
    (field: keyof FlaggedSegments, segments: [number, number][]) =>
      setFlagged((prev) => ({ id, segments: { ...(prev.id === id ? prev.segments : {}), [field]: segments } })),
    [id],
  );

  const { data: activity, isLoading } = useQuery({
    queryKey: ["activity", id],
    queryFn: () => getActivity(id!),
    enabled: !!id,
  });

  if (isLoading || !activity || !user) {
    return <div style={{ color: "var(--ink3)" }}>Loading…</div>;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      {activity.parent_activity_id && (
        <div style={{ fontSize: 13, color: "var(--ink2)" }}>
          This is one leg of a multisport session ·{" "}
          <Link to={`/activities/${activity.parent_activity_id}`} style={{ color: "var(--ember)", fontWeight: 600 }}>
            View full session
          </Link>
        </div>
      )}
      {activity.primary_activity_id && <DuplicateBanner activity={activity} />}
      <ThresholdHistoryIndicator activity={activity} />
      <ThresholdExclusionControl activity={activity} athleteId={user.id} />

      <Header activity={activity} />
      <StatRow activity={activity} />
      {activity.workout_id && <MatchedWorkoutCard activity={activity} />}
      <ActivityBestEffortsCard activity={activity} athleteId={user.id} />

      {activity.sport === "multisport" && <MultisportLegs activity={activity} />}

      {/* Any standalone activity can head a duplicate group; multisport sessions,
          their legs, and duplicates themselves cannot. */}
      {activity.sport !== "multisport" &&
        activity.sport !== "transition" &&
        !activity.parent_activity_id &&
        !activity.primary_activity_id && <DuplicatesCard activity={activity} />}

      <div style={{ display: "grid", gridTemplateColumns: "1.4fr 1fr", gap: 20 }}>
        <div>
          {activity.sport === "multisport" ? (
            <MultisportStreamChart activity={activity} />
          ) : (
            <StreamChart
              activity={activity}
              athlete={user}
              flagged={tab === "sources" && flagged.id === id ? flagged.segments : undefined}
              proposed={tab === "sources" && proposed.id === id ? proposed.segments : undefined}
            />
          )}
        </div>
        <ActivityRouteMap activity={activity} />
      </div>

      {SECTION_SPORTS.includes(activity.sport) && <ActivitySectionsCard activity={activity} />}

      <HydrationBlock activity={activity} />

      <div>
        <div style={{ display: "flex", gap: 4, borderBottom: "1px solid var(--line)", marginBottom: 16 }}>
          {TABS.map((t) => (
            <button
              key={t.key}
              onClick={() => setTab(t.key)}
              style={{
                border: "none",
                background: "none",
                padding: "0 0 10px",
                marginRight: 20,
                fontSize: 14,
                fontWeight: 700,
                borderBottom: tab === t.key ? "2px solid var(--ember)" : "2px solid transparent",
                color: tab === t.key ? "var(--ink)" : "var(--ink3)",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>

        {tab === "stats" && <StatsTab activity={activity} athlete={user} />}
        {tab === "laps" && <LapsTab activityId={activity.id} sport={activity.sport} workoutId={activity.workout_id} athlete={user} />}
        {tab === "zones" && <ZonesTab activity={activity} athleteId={user.id} />}
        {tab === "curves" && <CurvesTab activityId={activity.id} />}
        {tab === "sources" && <SourcesTab activity={activity} onFlagged={onFlagged} onProposed={onProposed} />}
      </div>

      <CommentsSection activityId={activity.id} />
    </div>
  );
}
