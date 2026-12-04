import { useState, type CSSProperties } from "react";
import type { PowerUnit, StepEndType, StepKind, Target2Type, TargetType, TargetStyle } from "../../api/types";
import { fmtDuration, isGroup, parseDuration, targetInfo, type Group, type Leaf, type Step, effectiveTargetStyle } from "./workoutTree";

// Fallback power reference (watts) used to convert a target when the toggle below is switched
// and the athlete hasn't set a real FTP/critical_run_power - matches the placeholder used
// throughout workoutTree.ts/workoutExport.ts for the same "no real threshold yet" case.
const DEFAULT_POWER_REFERENCE = 265;

const KINDS: StepKind[] = ["warmup", "block", "rec", "cool"];
const END_TYPES: StepEndType[] = ["time", "distance", "manual"];
const TARGET_TYPES: TargetType[] = ["power", "hr", "pace", "cadence", "open"];

const fieldStyle: CSSProperties = {
  padding: "8px 10px",
  borderRadius: 8,
  border: "1px solid var(--line)",
  background: "var(--elev)",
  fontSize: 13,
  fontWeight: 600,
  color: "var(--ink)",
  width: "100%",
};
const labelStyle: CSSProperties = { fontSize: 11, fontWeight: 600, color: "var(--ink3)" };

// A plain `value={fmtDuration(seconds)}` input reformats/re-pads on every keystroke,
// which resets the cursor to the end mid-edit. Keeping the displayed text as local
// state (only reformatted on blur, or when `key`-ing this per step id forces a remount
// on step switch) fixes that while still committing live via onChange as you type.
function DurationInput({ seconds, onChange }: { seconds: number; onChange: (seconds: number) => void }) {
  const [text, setText] = useState(() => fmtDuration(seconds));
  return (
    <input
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        onChange(parseDuration(e.target.value));
      }}
      onBlur={() => setText(fmtDuration(seconds))}
      style={{ ...fieldStyle, fontFamily: "monospace" }}
    />
  );
}
const TARGET_SHAPES: { value: TargetStyle | null; label: string }[] = [
  { value: null, label: "Single" },
  { value: "range", label: "Range" },
  { value: "ramp", label: "Ramp" },
];

const rampFromLabel: Record<TargetType, string> = {
  power: "FROM % FTP",
  hr: "FROM % MAX HR",
  pace: "FROM % PACE",
  cadence: "RPM",
  open: "FROM",
};

type DistanceUnit = "m" | "km" | "mi";
const METERS_PER_KM = 1000;
const METERS_PER_MILE = 1609.344;
const METERS_PER_UNIT: Record<DistanceUnit, number> = { m: 1, km: METERS_PER_KM, mi: METERS_PER_MILE };

// Purely a display default - this app has no stored unit preference anywhere (metric
// throughout), so this just picks a sensible starting unit each time the drawer opens on a
// step; it doesn't round-trip an originally-chosen unit across a reload, since only metres are
// stored. Defaults to km (the unit most runs/rides are naturally specified in) regardless of
// the step's current magnitude - switch to m or mi via the dropdown for track intervals etc.
function defaultDistanceUnit(): DistanceUnit {
  return "km";
}

// A plain `value={fmtDuration(seconds)}` input reformats/re-pads on every keystroke, which
// resets the cursor to the end mid-edit. Keeping the displayed text as local state (only
// reformatted on blur, or when `key`-ing this per step id forces a remount on step switch) fixes
// that while still committing live via onChange as you type - same pattern as DurationInput.
function DistanceInput({ meters, onChange }: { meters: number | null; onChange: (meters: number | null) => void }) {
  const [unit, setUnit] = useState<DistanceUnit>(defaultDistanceUnit);
  const displayValue = meters === null ? "" : Math.round((meters / METERS_PER_UNIT[unit]) * 100) / 100;

  return (
    <div style={{ display: "flex", gap: 8 }}>
      <input
        type="number"
        value={displayValue}
        onChange={(e) => {
          const raw = e.target.value;
          onChange(raw ? Math.round(Number(raw) * METERS_PER_UNIT[unit]) : null);
        }}
        style={{ ...fieldStyle, fontFamily: "monospace", flex: 1 }}
      />
      <select value={unit} onChange={(e) => setUnit(e.target.value as DistanceUnit)} style={{ ...fieldStyle, width: 76, flexShrink: 0 }}>
        <option value="m">m</option>
        <option value="km">km</option>
        <option value="mi">mi</option>
      </select>
    </div>
  );
}

export function StepDrawer({
  step,
  onChange,
  onRemove,
  onClose,
  powerReferenceWatts = null,
}: {
  step: Step | null;
  onChange: (step: Step) => void;
  onRemove: (id: string) => void;
  onClose: () => void;
  powerReferenceWatts?: number | null;
}) {
  if (!step) {
    return (
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 10, padding: "30px 6px" }}>
        <div style={{ fontSize: 13, color: "var(--ink3)", textAlign: "center", maxWidth: 220 }}>
          Select a step in the structure to edit its target, duration and notes.
        </div>
      </div>
    );
  }

  return isGroup(step) ? (
    <GroupDrawer step={step} onChange={onChange} onRemove={onRemove} onClose={onClose} />
  ) : (
    <LeafDrawer step={step} onChange={onChange} onRemove={onRemove} onClose={onClose} powerReferenceWatts={powerReferenceWatts} />
  );
}

function DrawerHeader({ title, onClose }: { title: string; onClose: () => void }) {
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
      <div style={{ fontSize: 15, fontWeight: 700, color: "var(--ink)" }}>{title}</div>
      <button
        onClick={onClose}
        style={{ width: 26, height: 26, borderRadius: 7, border: "1px solid var(--line)", background: "none", color: "var(--ink3)", cursor: "pointer" }}
      >
        ×
      </button>
    </div>
  );
}

function DeleteButton({ id, onRemove }: { id: string; onRemove: (id: string) => void }) {
  return (
    <button
      onClick={() => onRemove(id)}
      style={{
        textAlign: "center",
        padding: 9,
        borderRadius: 8,
        border: "1px solid rgba(196,51,42,0.3)",
        background: "none",
        color: "#c4332a",
        fontSize: 13,
        fontWeight: 600,
        cursor: "pointer",
      }}
    >
      Delete step
    </button>
  );
}

function GroupDrawer({ step, onChange, onRemove, onClose }: { step: Group; onChange: (step: Step) => void; onRemove: (id: string) => void; onClose: () => void }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <DrawerHeader title="Repeat group" onClose={onClose} />
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>REPEAT COUNT</label>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <button
            onClick={() => onChange({ ...step, repeat: Math.max(1, step.repeat - 1) })}
            style={{ width: 32, height: 32, borderRadius: 8, border: "1px solid var(--line)", background: "none", fontWeight: 700, cursor: "pointer" }}
          >
            –
          </button>
          <span style={{ fontFamily: "monospace", fontSize: 16, fontWeight: 700, minWidth: 24, textAlign: "center" }}>{step.repeat}</span>
          <button
            onClick={() => onChange({ ...step, repeat: step.repeat + 1 })}
            style={{ width: 32, height: 32, borderRadius: 8, border: "1px solid var(--line)", background: "none", fontWeight: 700, cursor: "pointer" }}
          >
            +
          </button>
        </div>
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>COACH NOTE</label>
        <textarea
          value={step.note}
          onChange={(e) => onChange({ ...step, note: e.target.value })}
          placeholder="Cue shown on-device during this step…"
          style={{ ...fieldStyle, minHeight: 56, resize: "vertical", fontFamily: "inherit" }}
        />
      </div>
      <DeleteButton id={step.id} onRemove={onRemove} />
    </div>
  );
}

function LeafDrawer({
  step,
  onChange,
  onRemove,
  onClose,
  powerReferenceWatts = null,
}: {
  step: Leaf;
  onChange: (step: Step) => void;
  onRemove: (id: string) => void;
  onClose: () => void;
  powerReferenceWatts?: number | null;
}) {
  const hasRange = step.target_type !== "open";
  const style = effectiveTargetStyle(step);
  const isSpread = step.target_low !== step.target_high;
  const isRange = style === "range";
  const preview = targetInfo(step, powerReferenceWatts);
  const powerReference = powerReferenceWatts ?? DEFAULT_POWER_REFERENCE;

  function setPowerUnit(unit: PowerUnit) {
    if (unit === step.power_unit) return;
    const lo = step.target_low;
    const hi = step.target_high;
    const convert = (v: number | null) =>
      v == null ? null : unit === "watts" ? Math.round((powerReference * v) / 100) : Math.round((v / powerReference) * 100);
    onChange({ ...step, power_unit: unit, target_low: convert(lo), target_high: convert(hi) });
  }

  // Switching between range and ramp keeps both values; only leaving or entering "single"
  // touches target_high.
  function setTargetShape(next: TargetStyle | null) {
    if (next === null) {
      onChange({ ...step, target_style: null, target_high: step.target_low });
      return;
    }
    const target_high = isSpread ? step.target_high : (step.target_low ?? 0) + (next === "ramp" ? 15 : 5);
    onChange({ ...step, target_style: next, target_high });
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <DrawerHeader title={step.kind[0].toUpperCase() + step.kind.slice(1)} onClose={onClose} />

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>STEP TYPE</label>
        <select value={step.kind} onChange={(e) => onChange({ ...step, kind: e.target.value as StepKind })} style={fieldStyle}>
          {KINDS.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>ENDS BY</label>
        <select value={step.end_type} onChange={(e) => onChange({ ...step, end_type: e.target.value as StepEndType })} style={fieldStyle}>
          {END_TYPES.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </div>

      {step.end_type === "time" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={labelStyle}>DURATION (HH:MM:SS)</label>
          <DurationInput
            key={step.id}
            seconds={step.duration || 0}
            onChange={(seconds) => onChange({ ...step, duration: seconds })}
          />
        </div>
      )}
      {step.end_type === "distance" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={labelStyle}>DISTANCE</label>
          <DistanceInput key={step.id} meters={step.distance} onChange={(meters) => onChange({ ...step, distance: meters })} />
        </div>
      )}

      <div style={{ height: 1, background: "var(--line)" }} />

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>PRIMARY TARGET</label>
        <select value={step.target_type} onChange={(e) => onChange({ ...step, target_type: e.target.value as TargetType })} style={fieldStyle}>
          {TARGET_TYPES.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </div>

      {step.target_type === "power" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={labelStyle}>POWER UNIT</label>
          <div style={{ display: "flex", gap: 4, background: "var(--elev)", border: "1px solid var(--line)", borderRadius: 8, padding: 3, width: "fit-content" }}>
            {(["pct_ftp", "watts"] as PowerUnit[]).map((u) => (
              <div
                key={u}
                onClick={() => setPowerUnit(u)}
                style={{
                  padding: "5px 12px",
                  fontSize: 12,
                  fontWeight: 600,
                  borderRadius: 6,
                  cursor: "pointer",
                  color: step.power_unit === u ? "var(--ink)" : "var(--ink3)",
                  background: step.power_unit === u ? "var(--card)" : "transparent",
                }}
              >
                {u === "pct_ftp" ? "% FTP" : "Watts"}
              </div>
            ))}
          </div>
        </div>
      )}

      {hasRange && (
        <>
          <div style={{ display: "flex", gap: 4, background: "var(--elev)", border: "1px solid var(--line)", borderRadius: 8, padding: 3, width: "fit-content" }}>
            {TARGET_SHAPES.map(({ value, label }) => (
              <button
                key={label}
                type="button"
                aria-pressed={style === value}
                // Range/Ramp need a low value to spread from; a descending pair can only be a ramp.
                disabled={
                  value !== null && (step.target_low == null || (value === "range" && step.target_low > (step.target_high ?? 0)))
                }
                onClick={() => setTargetShape(value)}
                style={{
                  padding: "5px 12px",
                  fontSize: 12,
                  fontWeight: 600,
                  border: "none",
                  borderRadius: 6,
                  cursor: "pointer",
                  color: style === value ? "var(--ink)" : "var(--ink3)",
                  background: style === value ? "var(--card)" : "transparent",
                }}
              >
                {label}
              </button>
            ))}
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 6 }}>
              <label style={labelStyle}>{isRange ? "LOW" : step.target_type === "power" && step.power_unit === "watts" ? "FROM WATTS" : rampFromLabel[step.target_type]}</label>
              <input
                type="number"
                value={step.target_low ?? ""}
                onChange={(e) => {
                  const v = e.target.value ? Number(e.target.value) : 0;
                  onChange({ ...step, target_low: v, target_high: step.target_low === step.target_high ? v : step.target_high });
                }}
                style={{ ...fieldStyle, fontFamily: "monospace" }}
              />
            </div>
            {isSpread && (
              <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 6 }}>
                <label style={labelStyle}>{isRange ? "HIGH" : "TO"}</label>
                <input
                  type="number"
                  value={step.target_high ?? ""}
                  onChange={(e) => onChange({ ...step, target_high: e.target.value ? Number(e.target.value) : 0 })}
                  style={{ ...fieldStyle, fontFamily: "monospace" }}
                />
              </div>
            )}
          </div>
          <div style={{ fontSize: 11.5, color: "var(--ink3)" }}>{preview.primary}</div>
        </>
      )}

      <div style={{ height: 1, background: "var(--line)" }} />

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>SECONDARY TARGET</label>
        <select value={step.target2_type} onChange={(e) => onChange({ ...step, target2_type: e.target.value as Target2Type })} style={fieldStyle}>
          <option value="none">None</option>
          <option value="cadence">Cadence</option>
        </select>
      </div>
      {step.target2_type === "cadence" && (
        <div style={{ display: "flex", gap: 10 }}>
          <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 6 }}>
            <label style={labelStyle}>RPM LOW</label>
            <input
              type="number"
              value={step.target2_low ?? ""}
              onChange={(e) => onChange({ ...step, target2_low: e.target.value ? Number(e.target.value) : 0 })}
              style={{ ...fieldStyle, fontFamily: "monospace" }}
            />
          </div>
          <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 6 }}>
            <label style={labelStyle}>RPM HIGH</label>
            <input
              type="number"
              value={step.target2_high ?? ""}
              onChange={(e) => onChange({ ...step, target2_high: e.target.value ? Number(e.target.value) : 0 })}
              style={{ ...fieldStyle, fontFamily: "monospace" }}
            />
          </div>
        </div>
      )}

      <div style={{ height: 1, background: "var(--line)" }} />

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <label style={labelStyle}>COACH NOTE</label>
        <textarea
          value={step.note}
          onChange={(e) => onChange({ ...step, note: e.target.value })}
          placeholder="Cue shown on-device during this step…"
          style={{ ...fieldStyle, minHeight: 56, resize: "vertical", fontFamily: "inherit" }}
        />
      </div>

      <DeleteButton id={step.id} onRemove={onRemove} />
    </div>
  );
}
