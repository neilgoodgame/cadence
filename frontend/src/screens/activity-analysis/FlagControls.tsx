import type { StreamFlags } from "../../api/types";
import { kindLabel } from "./flagControlsModel";
import type { FlagControlsModel } from "./flagControlsModel";

/** The detection controls - kind selector, Detect / Re-detect, threshold inputs - shared between
 * StreamFlagsCard (the activity page's DATA QUALITY card) and the editor's DETECT panel (issue
 * #671 PR 3). Same roles, labels and enablement as the card drew alone before the split; state
 * and requests live in flagControlsModel.ts. */

const SMALL_BUTTON: React.CSSProperties = {
  border: "1px solid var(--line)",
  borderRadius: 6,
  padding: "3px 8px",
  fontSize: 11,
  fontWeight: 600,
  background: "transparent",
  color: "var(--ink)",
  cursor: "pointer",
};

export function FlagControls({ title, model }: { title?: string; model: FlagControlsModel }) {
  return (
    <>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        {title && (
          <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", letterSpacing: "0.08em" }}>
            {title}
          </div>
        )}
        {model.kindOptions.length > 1 &&
          model.kindOptions.map((k) => (
            <button
              key={k}
              onClick={() => model.setKind(k)}
              style={{
                ...SMALL_BUTTON,
                background: model.kind === k ? "var(--elev)" : "transparent",
                color: model.kind === k ? "var(--ink)" : "var(--ink3)",
              }}
            >
              {kindLabel(k)}
            </button>
          ))}
        <button style={SMALL_BUTTON} disabled={model.detecting} onClick={model.detect}>
          {model.detectEnabled ? (model.detecting ? "Detecting…" : "Re-detect") : "Detect issues"}
        </button>
        {model.visibleThresholds.length > 0 && (
          <button
            style={{ ...SMALL_BUTTON, color: "var(--ink3)" }}
            onClick={model.toggleThresholds}
            aria-expanded={model.showThresholds}
          >
            {model.showThresholds ? "Hide thresholds" : "Thresholds"}
          </button>
        )}
      </div>

      {model.showThresholds && model.visibleThresholds.length > 0 && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 12, marginTop: 10 }}>
          {model.visibleThresholds.map((t) => (
            <label key={t.key} style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 11, color: "var(--ink3)" }}>
              {t.label}
              <input
                type="number"
                step={t.step}
                value={model.thresholds[t.key] ?? ""}
                placeholder={model.defaults ? String(model.defaults[t.key]) : "default"}
                onChange={(e) => {
                  const value = e.target.value;
                  model.setThreshold(t.key, value === "" ? undefined : Number(value));
                }}
                style={{
                  width: 96,
                  fontSize: 12,
                  padding: "3px 6px",
                  borderRadius: 6,
                  border: "1px solid var(--line)",
                  background: "var(--card)",
                  color: "var(--ink)",
                }}
              />
            </label>
          ))}
        </div>
      )}

      {model.detectEnabled && model.isError && (
        <div style={{ fontSize: 12, color: "var(--danger, #c0392b)", marginTop: 10 }}>
          {model.error instanceof Error ? model.error.message : "Something went wrong. Try again."}
        </div>
      )}
    </>
  );
}

/** Model / skipped-detector footnotes under the controls. Shared for the same reason: the editor
 * wants to explain a fit the same way the card does. */
export function ModelSummary({ data }: { data: StreamFlags }) {
  const lockSkipped = data.skipped.includes("cadence_lock") && (
    <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
      Cadence lock check skipped - it only applies to runs and walks.
    </div>
  );
  if (data.model) {
    const m = data.model;
    return (
      <>
        {lockSkipped}
        <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
          HR model: fitted on {m.fit_source === "activity" ? "this activity" : "recent activities"} · HR ≈{" "}
          {m.a.toFixed(0)} + {m.b.toFixed(2)}×power · RMSE {m.rmse_bpm.toFixed(1)} bpm · {m.n_samples}s
        </div>
      </>
    );
  }
  if (data.skipped.includes("hr_model")) {
    return (
      <>
        {lockSkipped}
        <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
          HR vs power check skipped - no power stream, not enough clean data to fit a model, or a multisport session.
        </div>
      </>
    );
  }
  return lockSkipped || null;
}
