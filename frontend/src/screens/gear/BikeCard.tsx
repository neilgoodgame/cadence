import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createComponent, getBike, listComponentTypes, updateBike, type ComponentInput } from "../../api/gear";
import { Card } from "../../components/Card";
import { COMPONENT_TYPES, type Bike, type ComponentType } from "../../api/types";
import { todayIso } from "../../lib/dates";
import { WEAR_STATUS_COLOR, WEAR_STATUS_LABEL, type WearStatus, componentWearStatus } from "../../lib/gear";
import { ComponentRow } from "./ComponentRow";

const inputStyle: React.CSSProperties = {
  padding: "6px 10px",
  borderRadius: 6,
  border: "1px solid var(--line)",
  background: "var(--elev)",
  fontSize: 13,
  color: "var(--ink)",
};

function worstStatus(statuses: WearStatus[]): WearStatus | null {
  if (statuses.includes("replace")) return "replace";
  if (statuses.includes("soon")) return "soon";
  if (statuses.length > 0) return "good";
  return null;
}

const typeLabel = (t: string) => t.replace(/_/g, " ");

interface AddComponentForm {
  type: ComponentType;
  name: string;
  brand: string;
  model: string;
  limitKm: string;
  limitHours: string;
  limitDays: string;
  fittedOn: string;
}

function emptyAddForm(): AddComponentForm {
  return { type: "chain", name: "", brand: "", model: "", limitKm: "", limitHours: "", limitDays: "", fittedOn: todayIso() };
}

/** Suggested limits from GET /v1/gear/component-types for one type - prefills only, and only
 * km/days axes have suggestions today (issue #690: the table is server data, not a frontend copy). */
function prefillsFor(types: { type: ComponentType; limit_km: number | null; limit_days: number | null }[] | undefined, type: ComponentType) {
  const entry = types?.find((t) => t.type === type);
  return {
    limitKm: entry?.limit_km != null ? String(entry.limit_km) : "",
    limitHours: "",
    limitDays: entry?.limit_days != null ? String(entry.limit_days) : "",
  };
}

export function BikeCard({ bike }: { bike: Bike }) {
  const [expanded, setExpanded] = useState(false);
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState<AddComponentForm>(emptyAddForm);
  // True once the athlete has typed in a limit field - then loading/re-switching the type stops
  // overwriting their numbers with prefills.
  const limitsTouched = useRef(false);
  const [editingDistance, setEditingDistance] = useState(false);
  const [distanceKmInput, setDistanceKmInput] = useState("");
  const queryClient = useQueryClient();

  const { data: detail } = useQuery({
    queryKey: ["bike", bike.id],
    queryFn: () => getBike(bike.id),
    enabled: expanded,
  });

  const { data: componentTypes } = useQuery({
    queryKey: ["component-types"],
    queryFn: listComponentTypes,
    enabled: expanded,
  });

  // First time the suggested-limit table arrives, seed the untouched add form with the current
  // type's prefills (a fresh form may have mounted before the fetch resolved).
  useEffect(() => {
    if (!componentTypes || limitsTouched.current) return;
    setForm((f) => ({ ...f, ...prefillsFor(componentTypes.data, f.type) }));
  }, [componentTypes]);

  const invalidateGearLists = () => {
    queryClient.invalidateQueries({ queryKey: ["components"] });
    queryClient.invalidateQueries({ queryKey: ["bikes"] });
    queryClient.invalidateQueries({ queryKey: ["bike", bike.id] });
  };

  const addMutation = useMutation({
    mutationFn: () => createComponent(bike.id, buildAddBody(form)),
    onSuccess: () => {
      setForm(emptyAddForm());
      limitsTouched.current = false;
      setAdding(false);
      invalidateGearLists();
    },
  });

  const updateDistanceMutation = useMutation({
    mutationFn: () => updateBike(bike.id, { distance_km: Number(distanceKmInput) }),
    onSuccess: () => {
      setEditingDistance(false);
      queryClient.invalidateQueries({ queryKey: ["bikes"] });
    },
  });

  function startEditingDistance(e: React.MouseEvent) {
    e.stopPropagation();
    setDistanceKmInput(String(bike.distance_km));
    setEditingDistance(true);
  }

  function chooseType(next: ComponentType) {
    // Switching type re-seeds the limit prefills for the new type (that's the point of the
    // suggestions), even over a touched-but-unparsed entry.
    limitsTouched.current = false;
    setForm((f) => ({ ...f, type: next, ...prefillsFor(componentTypes?.data, next) }));
  }

  const overall = detail
    ? worstStatus(detail.components.map((c) => componentWearStatus(c)).filter((s): s is WearStatus => s !== null))
    : null;

  return (
    <Card>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", cursor: "pointer" }} onClick={() => setExpanded(!expanded)}>
        <div>
          <div style={{ fontSize: 16, fontWeight: 700 }}>{bike.name}</div>
          <div style={{ fontSize: 12, color: "var(--ink3)", marginTop: 2 }}>
            {bike.kind.toUpperCase()}
            {bike.groupset && ` · ${bike.groupset}`}
          </div>
        </div>
        {overall && (
          <span
            style={{
              fontSize: 11,
              fontWeight: 600,
              padding: "2px 8px",
              borderRadius: 20,
              color: WEAR_STATUS_COLOR[overall],
              background: `${WEAR_STATUS_COLOR[overall]}22`,
            }}
          >
            {overall === "good" ? "All healthy" : WEAR_STATUS_LABEL[overall]}
          </span>
        )}
      </div>

      <div className="mono" style={{ display: "flex", gap: 18, marginTop: 12, fontSize: 13, color: "var(--ink2)", alignItems: "center" }}>
        {editingDistance ? (
          <span style={{ display: "flex", gap: 6, alignItems: "center" }} onClick={(e) => e.stopPropagation()}>
            <input
              type="number"
              value={distanceKmInput}
              onChange={(e) => setDistanceKmInput(e.target.value)}
              autoFocus
              style={{ ...inputStyle, width: 80, padding: "3px 8px" }}
            />
            <span>km</span>
            <button
              onClick={() => updateDistanceMutation.mutate()}
              disabled={updateDistanceMutation.isPending}
              style={{ border: "none", borderRadius: 6, background: "var(--ember)", color: "#fff", fontSize: 11, fontWeight: 700, padding: "3px 9px", cursor: "pointer" }}
            >
              {updateDistanceMutation.isPending ? "…" : "Save"}
            </button>
            <button
              onClick={() => setEditingDistance(false)}
              style={{ border: "none", background: "none", color: "var(--ink3)", fontSize: 11, cursor: "pointer" }}
            >
              Cancel
            </button>
          </span>
        ) : (
          <span style={{ display: "flex", gap: 6, alignItems: "center" }}>
            {bike.distance_km} km
            <button
              onClick={startEditingDistance}
              title="Edit distance"
              style={{ border: "none", background: "none", color: "var(--ink3)", fontSize: 12, cursor: "pointer", padding: "0 2px", lineHeight: 1 }}
            >
              ✎
            </button>
          </span>
        )}
        <span>{bike.hours}h</span>
        <span>{bike.rides} rides</span>
        <span>{bike.components} components</span>
      </div>

      {expanded && detail && (
        <div style={{ marginTop: 14 }}>
          {detail.components.map((component) => (
            <ComponentRow key={component.id} component={component} />
          ))}

          {adding ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 10 }}>
              <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                <select
                  aria-label="Component type"
                  value={form.type}
                  onChange={(e) => chooseType(e.target.value as ComponentType)}
                  style={inputStyle}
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
                  style={{ ...inputStyle, width: 180 }}
                />
                <input
                  aria-label="Brand"
                  placeholder="Brand"
                  value={form.brand}
                  onChange={(e) => setForm({ ...form, brand: e.target.value })}
                  style={{ ...inputStyle, width: 100 }}
                />
                <input
                  aria-label="Model"
                  placeholder="Model"
                  value={form.model}
                  onChange={(e) => setForm({ ...form, model: e.target.value })}
                  style={{ ...inputStyle, width: 160 }}
                />
              </div>
              <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
                  Limit km
                  <input
                    type="number"
                    min={0}
                    value={form.limitKm}
                    onChange={(e) => {
                      limitsTouched.current = true;
                      setForm({ ...form, limitKm: e.target.value });
                    }}
                    style={{ ...inputStyle, width: 80 }}
                  />
                </label>
                <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
                  Limit h
                  <input
                    type="number"
                    min={0}
                    step={0.5}
                    value={form.limitHours}
                    onChange={(e) => {
                      limitsTouched.current = true;
                      setForm({ ...form, limitHours: e.target.value });
                    }}
                    style={{ ...inputStyle, width: 72 }}
                  />
                </label>
                <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
                  Limit days
                  <input
                    type="number"
                    min={0}
                    value={form.limitDays}
                    onChange={(e) => {
                      limitsTouched.current = true;
                      setForm({ ...form, limitDays: e.target.value });
                    }}
                    style={{ ...inputStyle, width: 72 }}
                  />
                </label>
                <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: "var(--ink2)" }}>
                  Fitted on
                  <input
                    type="date"
                    value={form.fittedOn}
                    onChange={(e) => setForm({ ...form, fittedOn: e.target.value })}
                    style={inputStyle}
                  />
                </label>
                <button
                  onClick={() => addMutation.mutate()}
                  disabled={!(form.name.trim() || form.model.trim() || form.brand.trim()) || addMutation.isPending}
                  style={{ border: "none", borderRadius: 6, background: "var(--ember)", color: "#fff", fontSize: 12, fontWeight: 700, padding: "6px 12px" }}
                >
                  Add
                </button>
                <button
                  onClick={() => {
                    setAdding(false);
                    setForm(emptyAddForm());
                    limitsTouched.current = false;
                  }}
                  style={{ border: "none", background: "none", color: "var(--ink3)", fontSize: 12 }}
                >
                  Cancel
                </button>
              </div>
              {addMutation.isError && addMutation.error && (
                <div style={{ fontSize: 12, color: "#e0442e" }}>{addMutation.error.message}</div>
              )}
            </div>
          ) : (
            <button
              onClick={() => {
                setForm(emptyAddForm());
                limitsTouched.current = false;
                setAdding(true);
              }}
              style={{ border: "none", background: "none", color: "var(--ember)", fontSize: 12, fontWeight: 600, marginTop: 10, padding: 0 }}
            >
              + Add component
            </button>
          )}
        </div>
      )}
    </Card>
  );
}

/** Only non-empty fields go on the wire; limits must be positive to count ("no limit" is left
 * out entirely on create). */
function buildAddBody(form: AddComponentForm): ComponentInput {
  const body: ComponentInput = { type: form.type, installed_on: form.fittedOn };
  if (form.name.trim()) body.name = form.name.trim();
  if (form.brand.trim()) body.brand = form.brand.trim();
  if (form.model.trim()) body.model = form.model.trim();
  const km = Number(form.limitKm);
  if (form.limitKm.trim() !== "" && km > 0) body.limit_km = km;
  const hours = Number(form.limitHours);
  if (form.limitHours.trim() !== "" && hours > 0) body.limit_hours = hours;
  const days = Number(form.limitDays);
  if (form.limitDays.trim() !== "" && days > 0) body.limit_days = days;
  return body;
}
