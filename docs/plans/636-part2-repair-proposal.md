# #636 Part 2: Repair proposal (review before apply)

Part 2 of 3 for issue #636: [detect](636-part1-detection.md) → **propose** → [apply](636-part3-apply-repair.md).
This part is read-only and nothing is persisted. It depends on Part 1, which provides segments and the HR model.

## Why a separate step
Single-source repair invents data. The user must be able to see exactly what will replace the bad seconds, and judge it, before anything is written. The same proposal function is reused by Part 3's apply, so what was reviewed is what gets written.

## Fill rules (`method`)

| method | Behaviour |
|---|---|
| `auto` (default) | segment < `interpolateMaxS` (30 s) → `interpolate`; otherwise → `model` |
| `interpolate` | linear ramp between the left and right anchors |
| `model` | Part 1 B prediction `a + b·P̃(t) + c·t`, offset-blended to the anchors |

- **Anchors:** the median of the 5 trusted seconds just outside each end. "Trusted" means not inside any flagged segment.
  - **t = 0 / stream-start segment:** no left anchor. Use the median of the first 10 trusted seconds after the run, as #636 says, and hold it flat for `interpolate`. For `model`, the model value is used directly, matched only on the right.
  - **Stream-end segment:** the mirror image.
  - No anchor on either side → 400.
- **Offset blend (model):** with `rL = anchorL - HR̂(startT-1)` and `rR = anchorR - HR̂(endT+1)`, set `proposed(t) = HR̂(t) + rL + (rR - rL)·(t - startT)/(endT - startT)`. This keeps the fill continuous with the real data at both ends.
- **No power** (model impossible): `auto` falls back to `interpolate` and reports `fallback: "no_power"`. An explicit `model` → 400.
- **Clamp:**
  - HR to `[max(40, restingHr), maxHr]` from the athlete thresholds, or [40, 210] if unset.
  - Power to `[0, 2.5 × FTP]`.
  - Values are rounded to integers, the way `Record` stores them.
- `field=power` supports `interpolate` only (no power model).

## API
`POST v1/activities/<id>/streams/repair-proposal`. It is a POST because the body can be large, and it is still read-only.

```json
{ "field": "heartrate",
  "segments": "flagged" | [[startT, endT], ...],
  "kind": "all", "params": { ... Part 1 params ... },   // required when "flagged"
  "method": "auto", "interpolateMaxS": 30 }
```

Response:

```json
{ "field": "heartrate", "method": "auto",
  "model": { "a":..., "b":..., "c":..., "tauS":45, "r2":..., "nSamples":..., "fitSource":"activity" },
  "segments": [
    { "startT": 30, "endT": 900, "methodUsed": "model", "fallback": null,
      "anchors": { "left": 79, "right": 116 },
      "t": [...], "original": [...], "proposed": [...],
      "stats": { "meanDelta": -38.2, "maxAbsDelta": 52 } } ] }
```

- The 3600 s total cap is shared with patch. Segments overlapping an active patch → 409, as in patch.
- Services: `backend/activities/stream_repair_proposal.py` and `backend_java/.../activities/ActivityStreamRepairProposalService.java`. Both call the Part 1 model fit (`hr_model_detection.fit_model` / `HrPowerModel.fit`); they do not re-implement it. The maths lives in a pure function, `propose(primary, power, segments, model, method)`, so it can be unit-tested without the DB.
- `openapi.yaml`: new path and schemas.

## MCP
`propose_stream_repair(activityId, field, segments, kind?, params?, method?, interpolateMaxS?)`, read scope, in both `backend/activities/mcp.py` and `ActivityReadTools.java`.
- Returns the same shape, but `t`/`original`/`proposed` are downsampled to 15 s once a segment is longer than 120 s, matching `get_activity_stream_summary`. Full-resolution `stats` are always included.
- The tool description says this only proposes; `clean_stream` (Part 3) applies.

## Frontend
- `frontend/src/api/activities.ts`: `proposeStreamRepair`.
- `StreamFlagsCard.tsx`: each segment gets a "Propose fix" button with a method selector (Auto / Interpolate / Model).
- The HR chart shows `proposed` as a dashed overlay on top of `original` over the segment, plus a small panel showing method used, anchors, mean/max delta, and model R² and source.
- The proposal is held in component state and passed to Part 3's Apply.

## Tests (mirrored pure-function fixtures + endpoint tests)
- Ramp maths: `[100 … 200]` gap with anchors 100/200 → exact linear values.
- Model continuity: `|proposed(startT) - anchorL|` and `|proposed(endT) - anchorR|` are each at most 1.
- t = 0 segment: flat at the post-run median (interpolate); right-matched (model).
- Clamp: model extrapolation above `maxHr` is clamped.
- No power: `auto` → `interpolate` with `fallback="no_power"`; `model` → 400.
- A 29 s segment → `interpolate` and a 30 s segment → `model` under `auto`.
- Endpoint: nothing persisted (the row count of `Record`/`StreamPatch` is unchanged). Overlap with an active patch → 409.

## Verification
- Unit and integration suites in both backends, plus frontend tests.
- Staging MCP: `propose_stream_repair(act_8qqwz4grl6kdfa, heartrate, segments="flagged", kind="all")`. Expect the lock block filled by `model` at ≈ 110-125 bpm, rising from the start anchor, and the 870 spike `interpolate`d. Review the result in the UI overlay.
