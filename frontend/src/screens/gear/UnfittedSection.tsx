import { useQuery } from "@tanstack/react-query";
import { listComponents } from "../../api/gear";
import { Card } from "../../components/Card";
import { ComponentRow } from "./ComponentRow";

/** Parts not currently fitted to any bike (GET /v1/gear/components, current_bike_id null -
 * includes retired ones, which bike-detail lists no longer show). Issue #690: they must stay
 * visible somewhere, so they get their own plain section under the bikes. */
export function UnfittedSection() {
  const { data } = useQuery({ queryKey: ["components"], queryFn: listComponents });

  const items = (data?.data ?? []).filter((c) => c.current_bike_id === null);
  if (items.length === 0) return null;

  return (
    <div>
      <h2 style={{ fontSize: 18, fontWeight: 700, margin: "0 0 14px" }}>Not fitted</h2>
      <Card style={{ padding: "4px 16px" }}>
        {items.map((component, i) => (
          <ComponentRow key={component.id} component={component} divider={i > 0} />
        ))}
      </Card>
    </div>
  );
}
