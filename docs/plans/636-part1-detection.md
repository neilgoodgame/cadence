# #636 Part 1: HR/power artefact detection (single-source)

Part 1 of 3 for issue #636: **detect** → [propose](636-part2-repair-proposal.md) → [apply](636-part3-apply-repair.md).
This part is read-only and ships on its own.

## Context

`act_8qqwz4grl6kdfa` (2026-11-27, watch-only run, no second HR source):

| t (s)      | HR (bpm) | Cadence | Power (W) | Reading |
|------------|----------|---------|-----------|---------|
| 0-30       | 59 → 155 | 49 → 80 | ~220      | +76 bpm in about 15 s, not physiological |
| 30-~900    | 152-160 flat | 77-80 flat | 190-260 | HR ≈ 2 × cadence (≈ steps/min): **cadence lock** |
| ~870       | 178      | 80      | 266       | one-off spike |
| ~900       | 160 → 115 | 80     | ~230      | lock releases; power and cadence unchanged |
| 900-end    | 110-135  | ~80     | ~230      | true pulse |

Today `detect_stream_flags(heartrate, cadence_lock)` returns only `[1940, 1999]` (unconfirmed), which is a false hit.
`CadenceLockDetector` looks for HR *correlating* with cadence variation. It deliberately skips windows whose cadence coefficient of variation is below `MIN_CADENCE_CV = 0.02`. A steady lock (flat HR on flat cadence) is the most common real case, and it is invisible to that design.
HR contact-loss needs a reference stream. No detector exists for upward spikes.

## Scope

Three reference-free detectors and a combined `kind=all`, in both backends, over REST, MCP and UI.
The reference stream is optional and only raises confidence (`referenceConfirmed`). It is never required.

### Conventions
- One file per detector, as pure functions/classes with no DB access:
  - Python: `backend/activities/<name>_detection.py`.
  - Java: `backend_java/src/main/java/com/cadence/api/activities/calc/<Name>Detector.java`.
  - Each file's header says "mirrors X - keep in sync".
- Thresholds are named constants. Each can be overridden by an optional request param, and the response echoes the effective values used.
- Output segment shape is `[startT, endT]` inclusive, normalised in the flag service like today.
- New fields on Java records are **appended last** (see `backend_java/CLAUDE.md`, positional records).

### A. Level lock (`kind=cadence_lock`, `field=heartrate`)
This rewrites `cadence_lock_detection.py` and `CadenceLockDetector.java`. The correlation path is removed: #540 shipped its thresholds untested, and level matching covers the case it targeted.

```python
for k in (2, 1):                      # cadence stored per-leg (x2) or as steps/min (x1)
    steps = cadence * k
    locked_k = (hr - steps).abs().rolling(min_duration_s, center=True).max() <= tolerance_bpm
k = argmax(locked_k.sum())            # keep the multiplier that explains more seconds
runs = consecutive True runs of locked_k, length >= min_duration_s
```

| Param | Default | Notes |
|---|---|---|
| `toleranceBpm` | 3 | |
| `minDurationS` | 60 | also the rolling window |

- Rolling windows are time-indexed over seconds present. A gap longer than 5 s breaks a run.
- With a `reference` HR, `referenceConfirmed = true` when the median of `|primary - reference|` over the run is above `toleranceBpm × 3`, and the reference does not itself track steps.
- Response adds `multiplier` (1 or 2) per run.

### B. Power-to-HR model residual (`kind=hr_model`, `field=heartrate`)
New files `hr_model_detection.py` / `HrPowerModel.java`. This is the general check: one model catches locks, dropouts and stuck values without a special rule for each.

- `P̃(t)` = exponentially smoothed power, `tau` = 45 s (allowed range 30-60).
- Model: `HR(t) = a + b·P̃(t) + c·t_minutes` (linear drift term). Fit by ordinary least squares.
- **Trusted samples:**
  1. Use the same activity, excluding seconds flagged by A or C. Also exclude the first 120 s, which is HR onset lag.
  2. Fit, drop seconds with `|residual| > 2 × residualBpm`, then refit once.
  3. If fewer than 600 trusted seconds remain, or R² < 0.3, refit on the athlete's same-sport activities with power from the last 30 days. Pool the fit across them, with a per-activity intercept `a` and shared `b` and `c`.
- Flag stretches where `|HR - HR̂| > residualBpm` for at least `minDurationS`.
- The response includes `model: {a, b, c, tauS, r2, nSamples, fitSource: "activity" | "recent"}`. Part 2 reuses it.
- No power stream → `400 ValidationException("hr_model needs a power stream")`.

| Param | Default |
|---|---|
| `tauS` | 45 |
| `residualBpm` | 15 |
| `minDurationS` | 30 |

### C. Spikes (`kind=spike`, `field=heartrate|power`)
New files `spike_detection.py` / `SpikeDetector.java` (as #636 §1, using this algorithm).

- **Hampel filter:** over a centred `windowS` window, flag `|x - median| > nSigma × 1.4826 × MAD`. Near t = 0 and the end, the window is one-sided (truncated) rather than skipped.
- **Rate limit (HR):** flag when `|ΔHR| > maxRateBpmPerS` per second, *except* within 60 s after a power step up. A step up is a rise of more than 30% in the 10 s power mean.
- **Power** uses the #636 thresholds as the level gate: more than 1.75 × FTP and more than 3 × the 60 s rolling median.
- Merge flagged seconds that are no more than 2 s apart into runs. Runs longer than 30 s are left to A or B.

| Param | Default |
|---|---|
| `windowS` | 21 (range 15-31, odd) |
| `nSigma` | 3 |
| `maxRateBpmPerS` | 4.5 |

### `kind=all`
- Runs A, B and C (B only if power exists, otherwise it is silently skipped and listed in `skipped`), plus the existing `contact_loss`.
- Returns the union of segments. Overlapping segments merge, with `kinds: [...]` listing every detector that hit.
- `referenceConfirmed` is true only if every merged part was confirmed.
- Dedupe rule from #636: when a run matches both `contact_loss` and `spike`, `contact_loss` is listed first.

## Surfaces

| Layer | Python | Java |
|---|---|---|
| Dispatch | `backend/activities/stream_flag_service.py` | `activities/ActivityStreamFlagService.java` |
| REST | `views.py` / `serializers.py` (`GET v1/activities/<id>/streams/flags`, `urls.py:87`) | `ActivityController.java` |
| MCP | `mcp.py:762` `detect_stream_flags` | `mcp/tools/activities/ActivityReadTools.java:285` |

- `kind` enum: `contact_loss | cadence_lock | hr_model | spike | all`.
- Optional params as listed in the tables above.
- Response per segment: `startT, endT, kinds[], referenceConfirmed, multiplier?`. Top level: `params` (effective values), `model?`, `skipped[]`.
- `openapi.yaml` (`/v1/activities/{id}/streams/flags` at ~line 1323 and the schema at ~6688): update the enum, params and response fields. Note that `referenceConfirmed` can be false.
- Frontend:
  - `frontend/src/api/types.ts` and `activities.ts`.
  - `screens/activity-analysis/StreamFlagsCard.tsx`: a kind selector (Level lock / HR model / Spikes / All), a collapsible thresholds panel, and an "unconfirmed" chip. Segments also show on the HR chart as shaded bands.

## Tests
Shared array fixtures as JSON under `backend/activities/tests/fixtures/stream_flags/*.json` (`{hr, cadence, power, params, expected}`), loaded by pytest and copied verbatim to `backend_java/src/test/resources/stream_flags/`. This is the parity guard.

| Fixture | Expect |
|---|---|
| steady lock, HR = 2 × cadence ± 2, 600 s, then a 40 bpm drop | A: one run, multiplier 2 |
| same with HR = cadence | A: multiplier 1 |
| 59 s lock | A: none (at default 60) |
| steady hard run at HR ≈ 2 × cadence for the whole activity | A flags it: documented known limitation; B does not flag it |
| synthetic `a + b·P̃` HR with a +40 bpm 120 s block injected | B: one run ≈ the block |
| clean synthetic run | A, B and C: none |
| single 178 in a 155 stream | C: one 1 s run |
| t = 0 spike (first 5 s at 200) | C: run starting at 0 |
| genuine hard start (HR +6 bpm/s just after a power step) | C: none |
| excerpt of `act_8qqwz4grl6kdfa` (anonymised arrays) | all: lock ≈ [30, 900], spike ≈ 870 |

Also add integration tests per backend for the flags endpoint and MCP tool: new kinds, params echo, `hr_model` with no power → 400, `all` merge and `kinds[]`. Use unique fixture prefixes (see the Java CLAUDE.md gotcha).

## Known limitations
- A level lock cannot tell a real HR that happens to sit at the step rate from a lock. The `kinds[]` list shows whether B agrees, and the user decides.
- The model assumes roughly steady conditions. Heat drift beyond linear, or long descents, can give false positives. R² and `fitSource` are shown so the fit can be judged.

## Verification
- `cd backend_java && ./gradlew unitTest && ./gradlew integrationTest`, `pytest backend/activities`, `cd frontend && npm test`.
- `docker compose up -d --build` before any manual browser check.
- Staging MCP: `detect_stream_flags(act_8qqwz4grl6kdfa, heartrate, kind=all)`. Expect a lock at ≈ [30, 900] with `kinds` including `cadence_lock` and `hr_model`, and a spike at ≈ 870.
