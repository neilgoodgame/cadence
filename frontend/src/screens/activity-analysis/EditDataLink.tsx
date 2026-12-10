import { Link } from "react-router-dom";
import { editorFieldFor, type ChartMetric } from "./chartMetric";

/** The stream editor's way in (issue #671), shared by the two chart shapes.
 *
 * One component rather than two copies, because both entry points have to agree on the same two
 * rules, which live in `chartMetric.ts`: which editor a metric opens, and that a metric with
 * nothing recorded offers no edit. On a multisport session the editor it opens is the session's own,
 * which refuses the session and lists its legs - a session is never edited as one piece.
 */
export function EditDataLink({
  activityId,
  metric,
  /** False when the stream on screen has no readings to repair: a two-click round trip whose only
   * landing is "this activity recorded no power" is worse than no button at all. */
  editable,
}: {
  activityId: string;
  metric: ChartMetric;
  editable: boolean;
}) {
  if (!editable) {
    return null;
  }

  return (
    <Link
      to={`/activities/${activityId}/edit/${editorFieldFor(metric)}`}
      title="Open the stream editor"
      style={{
        marginLeft: "auto",
        alignSelf: "flex-start",
        border: "1px solid var(--line)",
        borderRadius: 8,
        padding: "6px 12px",
        fontSize: 13,
        fontWeight: 600,
        textDecoration: "none",
        background: "transparent",
        color: "var(--ink)",
      }}
    >
      Edit data
    </Link>
  );
}
