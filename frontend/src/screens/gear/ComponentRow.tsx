import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { deleteComponent, serviceComponent, updateComponent, type ComponentUpdateInput } from "../../api/gear";
import { COMPONENT_TYPES, type Component, type ComponentType } from "../../api/types";
import { todayIso } from "../../lib/dates";
import {
  WEAR_STATUS_COLOR,
  componentDisplayName,
  componentWear,
  componentWearStatus,
  currentInstallation,
  formatComponentTotals,
  formatComponentWearLabel,
} from "../../lib/gear";

const formInputStyle: React.CSSProperties = {
  padding: "4px 8px",
  borderRadius: 6,
  border: "1px solid var(--line)",
  background: "var(--elev)",
  fontSize: 12,
  color: "var(--ink)",
};

const linkButtonStyle: React.CSSProperties = {
  border: "none",
  background: "none",
  color: "var(--ember)",
  fontSize: 12,
  fontWeight: 600,
  padding: 0,
};

const typeLabel = (t: string) => t.replace(/_/g, " ");

interface EditForm {
  type: ComponentType;
  name: string;
  brand: string;
  model: string;
  limitKm: string;
  limitHours: string;
  limitDays: string;
  installedOn: string;
}

/** A limit input's PATCH value: undefined = unchanged (don't send it). Clearing a stored limit
 * sends 0 - the API treats both an omitted field and an explicit null as "leave unchanged", so
 * 0 is the only way to clear, and the UI reads limit <= 0 as "no limit". */
function limitPatchValue(input: string, stored: number | null): number | undefined {
  const trimmed = input.trim();
  if (trimmed === "") return stored != null && stored > 0 ? 0 : undefined;
  const n = Number(trimmed);
  if (Number.isNaN(n) || n < 0 || n === stored) return undefined;
  return n;
}

const limitDisplay = (limit: number | null) => (limit != null && limit > 0 ? String(limit) : "");

export function ComponentRow({ component, divider = true }: { component: Component; divider?: boolean }) {
  const queryClient = useQueryClient();
  const [loggingService, setLoggingService] = useState(false);
  const [form, setForm] = useState<EditForm | null>(null);

  const invalidate = () => {
    // Any component change can move it between the bike lists (retire/unfit) and shifts the
    // bike rows' component counts, so refresh both entry points.
    queryClient.invalidateQueries({ queryKey: ["components"] });
    queryClient.invalidateQueries({ queryKey: ["bikes"] });
    if (component.current_bike_id) {
      queryClient.invalidateQueries({ queryKey: ["bike", component.current_bike_id] });
    }
  };

  const serviceMutation = useMutation({
    mutationFn: () => serviceComponent(component.id, { action: "replaced", reset: true }),
    onSuccess: () => {
      setLoggingService(false);
      invalidate();
    },
  });
  const deleteMutation = useMutation({
    mutationFn: () => deleteComponent(component.id),
    onSuccess: invalidate,
  });
  const editMutation = useMutation({
    mutationFn: (body: ComponentUpdateInput) => updateComponent(component.id, body),
    onSuccess: () => {
      setForm(null);
      invalidate();
    },
  });
  const retireMutation = useMutation({
    mutationFn: () => updateComponent(component.id, { retired_on: todayIso() }),
    onSuccess: invalidate,
  });

  const fitting = currentInstallation(component);
  const retired = component.retired_on !== null;
  const wear = componentWear(component);
  const status = componentWearStatus(component);
  const fraction = wear ? Math.min(wear.fraction, 1) : 0;

  function startEditing() {
    editMutation.reset();
    setForm({
      type: component.type,
      name: component.name ?? "",
      brand: component.brand ?? "",
      model: component.model ?? "",
      limitKm: limitDisplay(component.limit_km),
      limitHours: limitDisplay(component.limit_hours),
      limitDays: limitDisplay(component.limit_days),
      installedOn: fitting?.installed_on ?? "",
    });
  }

  function saveEdit() {
    if (!form) return;
    const body: ComponentUpdateInput = {};
    if (form.type !== component.type) body.type = form.type;
    if (form.name.trim() !== component.name) body.name = form.name.trim();
    if (form.brand.trim() !== component.brand) body.brand = form.brand.trim();
    if (form.model.trim() !== component.model) body.model = form.model.trim();
    const km = limitPatchValue(form.limitKm, component.limit_km);
    if (km !== undefined) body.limit_km = km;
    const hours = limitPatchValue(form.limitHours, component.limit_hours);
    if (hours !== undefined) body.limit_hours = hours;
    const days = limitPatchValue(form.limitDays, component.limit_days);
    if (days !== undefined) body.limit_days = days;
    // Editing the fitting date re-runs its totals, so it's only offered while fitted.
    if (fitting && form.installedOn && form.installedOn !== fitting.installed_on) {
      body.installed_on = form.installedOn;
    }
    if (Object.keys(body).length === 0) {
      setForm(null);
      return;
    }
    editMutation.mutate(body);
  }

  function removeComponent() {
    if (!window.confirm(`Remove ${componentDisplayName(component)}? Its service history goes too.`)) return;
    deleteMutation.mutate();
  }

  function retireComponent() {
    if (!window.confirm("Retire this component? That ends its life and closes the current fitting.")) return;
    retireMutation.mutate();
  }

  const displayName = componentDisplayName(component);
  const nameWasGiven = (component.name ?? "").trim() !== "";

  if (retired) {
    // End of life: muted, and never a wear bar (issue #690).
    return (
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: 6,
          padding: "10px 0",
          borderTop: divider ? "1px solid var(--line)" : "none",
          opacity: 0.55,
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: "var(--ink3)" }}>
            {displayName}
            {nameWasGiven && component.model && (
              <span style={{ color: "var(--ink3)", fontWeight: 400 }}> · {component.model}</span>
            )}
          </div>
          <span style={{ fontSize: 11, fontWeight: 600, color: "var(--ink3)" }}>retired</span>
        </div>
        <div className="mono" style={{ fontSize: 12, color: "var(--ink3)" }}>
          {formatComponentTotals(component)}
        </div>
        <div style={{ display: "flex", gap: 12 }}>
          <button onClick={removeComponent} style={{ ...linkButtonStyle, color: "#e0442e" }}>
            Remove
          </button>
        </div>
      </div>
    );
  }

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 6,
        padding: "10px 0",
        borderTop: divider ? "1px solid var(--line)" : "none",
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
        <div style={{ fontSize: 13, fontWeight: 600 }}>
          {displayName}
          {nameWasGiven && component.model && (
            <span style={{ color: "var(--ink3)", fontWeight: 400 }}> · {component.model}</span>
          )}
        </div>
        {wear && (
          <span className="mono" style={{ fontSize: 12, color: "var(--ink2)", whiteSpace: "nowrap" }}>
            {formatComponentWearLabel(wear)}
          </span>
        )}
      </div>

      <div className="mono" style={{ fontSize: 12, color: "var(--ink2)" }}>
        {formatComponentTotals(component)}
      </div>

      {/* Single wear bar for whichever of km/hours/days is closest to its limit; no bar at all
          when no limit is set. Warning colours start at 90% (componentWearStatus). */}
      {wear && (
        <div style={{ height: 6, borderRadius: 4, background: "var(--elev)", overflow: "hidden" }}>
          <div
            style={{
              height: "100%",
              width: `${fraction * 100}%`,
              background: WEAR_STATUS_COLOR[status ?? "good"],
            }}
          />
        </div>
      )}

      <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
        <button onClick={() => setLoggingService(true)} style={linkButtonStyle}>
          Log replacement
        </button>
        <button onClick={startEditing} disabled={editMutation.isPending} style={linkButtonStyle}>
          Edit
        </button>
        {fitting && (
          <button onClick={retireComponent} disabled={retireMutation.isPending} style={{ ...linkButtonStyle, color: "var(--ink3)" }}>
            Retire
          </button>
        )}
        <button onClick={removeComponent} style={{ ...linkButtonStyle, color: "#e0442e" }}>
          Remove
        </button>
      </div>

      {form && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
            <select
              aria-label="Component type"
              value={form.type}
              onChange={(e) => setForm({ ...form, type: e.target.value as ComponentType })}
              style={formInputStyle}
            >
              {COMPONENT_TYPES.map((t) => (
                <option key={t} value={t}>
                  {typeLabel(t)}
                </option>
              ))}
            </select>
            <input
              aria-label="Name"
              placeholder="Name (empty = brand + model)"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              style={{ ...formInputStyle, width: 170 }}
            />
            <input
              aria-label="Brand"
              placeholder="Brand"
              value={form.brand}
              onChange={(e) => setForm({ ...form, brand: e.target.value })}
              style={{ ...formInputStyle, width: 90 }}
            />
            <input
              aria-label="Model"
              placeholder="Model"
              value={form.model}
              onChange={(e) => setForm({ ...form, model: e.target.value })}
              style={{ ...formInputStyle, width: 150 }}
            />
          </div>
          <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
            <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
              Limit km
              <input
                type="number"
                min={0}
                value={form.limitKm}
                onChange={(e) => setForm({ ...form, limitKm: e.target.value })}
                style={{ ...formInputStyle, width: 70 }}
              />
            </label>
            <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
              Limit h
              <input
                type="number"
                min={0}
                step={0.5}
                value={form.limitHours}
                onChange={(e) => setForm({ ...form, limitHours: e.target.value })}
                style={{ ...formInputStyle, width: 64 }}
              />
            </label>
            <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
              Limit days
              <input
                type="number"
                min={0}
                value={form.limitDays}
                onChange={(e) => setForm({ ...form, limitDays: e.target.value })}
                style={{ ...formInputStyle, width: 64 }}
              />
            </label>
            {fitting && (
              <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
                Fitted on
                <input
                  type="date"
                  value={form.installedOn}
                  onChange={(e) => setForm({ ...form, installedOn: e.target.value })}
                  style={formInputStyle}
                />
              </label>
            )}
            <button
              onClick={saveEdit}
              disabled={editMutation.isPending}
              style={{ border: "none", borderRadius: 6, background: "var(--ember)", color: "#fff", fontSize: 12, fontWeight: 700, padding: "5px 12px" }}
            >
              {editMutation.isPending ? "…" : "Save"}
            </button>
            <button
              onClick={() => setForm(null)}
              style={{ border: "none", background: "none", color: "var(--ink3)", fontSize: 12, padding: 0 }}
            >
              Cancel
            </button>
          </div>
          {editMutation.isError && editMutation.error && (
            <div style={{ fontSize: 12, color: "#e0442e" }}>{editMutation.error.message}</div>
          )}
        </div>
      )}

      {loggingService && !form && (
        <div style={{ fontSize: 12, color: "var(--ink2)" }}>
          Resets this component's distance to 0.{" "}
          <button
            onClick={() => serviceMutation.mutate()}
            disabled={serviceMutation.isPending}
            style={{ ...linkButtonStyle, fontWeight: 700 }}
          >
            Confirm
          </button>{" "}
          <button onClick={() => setLoggingService(false)} style={{ border: "none", background: "none", color: "var(--ink3)", padding: 0 }}>
            Cancel
          </button>
        </div>
      )}
    </div>
  );
}
