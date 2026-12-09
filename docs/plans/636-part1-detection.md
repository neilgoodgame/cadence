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
| `toleranceBpm` | 5 | was 3, see below |
| `minDurationS` | 60 | also the rolling window |
| `lockMaxGapS` | 10 | off-lock or missing-HR seconds bridged inside one lock; 0 = the strict rolling rule |

- Implemented as within-tolerance runs with gaps of up to `lockMaxGapS` bridged **before** the `minDurationS` test.
  - With `lockMaxGapS=0` this is exactly the rolling-max rule above.
  - *Changed after testing on real data:* a lock that dropped a few HR samples was cut into pieces under 60 s, and each piece was then discarded.
- The reference rule is shared by A, B and C and lives in the flag service: when the reference covers at least half the segment, a median `|primary - reference|` above 15 bpm (heartrate) or 25% of the reference median (power) confirms it, and a smaller difference **drops** the segment (the reference agrees, so it wasn't an artefact). With less coverage, the segment is kept unconfirmed.
- Response adds `multiplier` (1 or 2) per run.

### B. Power-to-HR model residual (`kind=hr_model`, `field=heartrate`)
New files `hr_model_detection.py` / `HrPowerModel.java`. This is the general check: one model catches locks, dropouts and stuck values without a special rule for each.

- `P̃(t)` = exponentially smoothed power, `tau` = 45 s (allowed range 30-60).
- Model: `HR(t) = a + b·P̃(t) + c·t_minutes` (linear drift term). Fit by ordinary least squares.
- **Trusted samples:**
  1. Use the same activity, excluding seconds flagged by A or C. Also exclude the first 120 s, which is HR onset lag.
  2. Fit, drop seconds with `|residual| > 2 × residualBpm`, then refit once.
  3. The fit is trusted when it has at least 600 trusted seconds **and RMSE ≤ 0.5 × residualBpm**. Otherwise, refit on the athlete's same-sport activities from the last 30 days that have power (at most 10). Pool the fit across them, with a per-activity intercept `a` and shared `b` and `c` (the fixed-effects "within" estimator). If neither fit is trusted, `hr_model` goes in `skipped`.
     - *Changed during implementation:* the plan originally said R² < 0.3. R² is the wrong test, because a steady run has little HR variance to explain, so its R² is low even when the model predicts every second within a few bpm. That is exactly the situation a lock hides in. RMSE measures what detection depends on.
- Flag stretches where `|HR - HR̂| > residualBpm` for at least `minDurationS`.
  - Gaps of up to `modelMaxGapS` (default 10, unflagged or missing-HR seconds) are bridged before the length test, so a short tail after an HR dropout still runs to the end of the artefact.
- The response includes `model: {a, b, c, tau_s, r2, rmse_bpm, n_samples, fit_source: "activity" | "recent"}`. Part 2 reuses it.
- No power stream → `400 ValidationException("hr_model needs a power stream")`.

| Param | Default |
|---|---|
| `tauS` | 45 |
| `residualBpm` | 15 |
| `minDurationS` | 30 |
| `modelMaxGapS` | 10 |

### C. Spikes (`kind=spike`, `field=heartrate|power`)
New files `spike_detection.py` / `SpikeDetector.java` (as #636 §1, using this algorithm).

- **Hampel filter:** over a centred `windowS` window, flag `|x - median| > nSigma × 1.4826 × MAD`. Near t = 0 and the end, the window is one-sided (truncated) rather than skipped.
- A floor on robust sigma (3 bpm, 15 W) stops a flat stretch (MAD 0) from making every 1 bpm wobble an outlier.
- **Rate limit (HR):** a jump faster than `maxRateBpmPerS` that jumps back within 30 s flags the seconds in between. If the stream's first jump is a drop within 30 s of the start, the stream started inside a spike and the seconds before the drop are flagged (the t = 0 case). An upward jump within 60 s after a power step up (a rise of more than 30% and more than 30 W in the 10 s power mean) is the start of an effort and is ignored.
- **Power:** the level gate is more than 3 × the 60 s rolling median and, when set, more than 1.75 × FTP (critical run power for runs). A spike is a consecutive *elevated* run of at most **5 s** that contains a Hampel candidate.
  - *Changed during implementation:* run length is measured on the whole elevated run, because on a real 10-12 s sprint Hampel only flags the edges, and those edges would otherwise look like short spikes.
- Merge flagged seconds that are no more than 2 s apart into runs. Runs longer than 30 s (heartrate) or 5 s (power) are left to A or B.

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
- A spike that overlaps a `cadence_lock` / `hr_model` segment, or lies within `spikeAdjacentS` (default 10) of one, is folded into the nearest such segment (widening it, with no `spike` kind added) rather than listed separately. These spikes are the lock engaging or releasing. `kind=spike` on its own is unchanged.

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
  - `screens/activity-analysis/StreamFlagsCard.tsx`: a kind selector (All checks / Cadence lock / HR vs power / Spikes, plus Contact loss when a reference exists), a collapsible thresholds panel, kind chips, the lock multiplier, the model fit summary, and an "unconfirmed" chip. `referenceSourceId` is now optional; without it, the card only detects.
  - `SourcesTab.tsx`: a new always-shown "Data quality" card (heart rate and power, no reference). Before this, the flags card lived only inside the two-source comparison panel, so a watch-only activity could never reach it.
  - The Data quality card's segments are shaded on the main stream chart (heart rate and power) while the Sources tab is open. Not on the multisport chart.

## Tests
Shared array fixtures as JSON under `backend/activities/tests/fixtures/stream_flags/*.json`, built by `generate.py` in the same directory with hand-written expectations. They are copied verbatim to `backend_java/src/test/resources/stream-flag-fixtures/`, and `StreamFlagFixturesTest` also asserts that the two copies are byte-identical. This is the parity guard.

| Fixture | Expect |
|---|---|
| `cadence_lock_steady_x2`: HR = 2 × cadence ± 2 for 600 s, then a drop to 115 | A: one run [30, 629], multiplier 2 |
| `cadence_lock_steady_x1`: HR = cadence (steps/min device) | A: [120, 479], multiplier 1 |
| `cadence_lock_59s` | A: none (at default 60) |
| `cadence_lock_with_glitch`: one 178 inside a 600 s lock | A: one unsplit run |
| `hr_model_block`: synthetic `a + b·P̃` HR with a +40 bpm 120 s block | B: exactly the block |
| `hr_model_clean` | B: none |
| `spike_hr_single`: one 178 in a 155 stream | C: one 1 s run |
| `spike_hr_t0`: first 5 s at 200 | C: [0, 4] |
| `spike_hr_hard_start`: HR +6 bpm/s just after a power step | C: none |
| `spike_power_glitch`: 4 s at 1200 W (FTP 250) | C: [300, 303] |
| `spike_power_sprint`: 12 s at ~750 W (FTP 250) | C: none |

`real_*.json` hold the first 3000 s of `act_8qqwz4grl6kdfa` (from its FIT file, Stryd power) and the first 1800 s of the Chicago Marathon, for `cadence_lock` and `hr_model`. Their expected values are pinned detector output, checked against the lock visible in the data.

Also add integration tests per backend for the flags endpoint and MCP tool: new kinds, params echo, `hr_model` with no power → 400, `all` merge and `kinds[]`. Use unique fixture prefixes (see the Java CLAUDE.md gotcha).

## Real-data check (Chicago Marathon 2025, `act_inll0uvbuvljov`, local DB)
Wrist HR locked to 2 × cadence (170-178) from about 0:37 to 8:21, then dropped to about 133 at unchanged power. HR vs power fit: RMSE 3.5 bpm over about 12,150 s.

| | First version (3 bpm, no bridging) | After tuning | After code review |
|---|---|---|---|
| cadence_lock | 3 pieces in 0:41-8:07 | [41, 501] | same |
| hr_model | [37, 487] | [37, 501] | [120, 501] (first 120 s no longer flagged) |
| `all` | lock + model + separate spike at 8:19 | [37, 502] `cadence_lock, hr_model` | [41, 502] `cadence_lock, hr_model` |
| still flagged | spike [0, 1] (steep HR rise at the start) | same | same |
| new | | cadence_lock [10803, 10903]: walking after the finish, HR 117-121 at 122 spm. Real HR that happens to sit at the step rate; `hr_model` does not agree, so `kinds` shows only `cadence_lock`. | same |

The "After code review" column was run on 2026-12-04 at `20cb87d`, in both backends with identical segments, on the copy of this marathon in the local Java DB (`act_gn1311602olb4t`).

`act_8qqwz4grl6kdfa` (2026-11-27) is not in the local DB. Run on 2026-12-05 from its FIT file, Django only:

| Power used | cadence_lock | hr_model | `all` |
|---|---|---|---|
| Stryd | [25, 858] | [120, 913] (RMSE 2.5 bpm, 3243 s) | [25, 913] `cadence_lock, hr_model` |
| none (the file has no native power) | [25, 858] | 400, no power | [25, 858] |

The spike near 870 falls inside the Stryd segment. Without power, the 170-178 bpm stretch after 858 is not flagged by any check.

**Multisport files** (two, from fit-analyser, Django only): `cadence_lock` runs on the run legs and is skipped on the bike, transition and parent. Neither file has a lock, so this shows no false positives, not detection. `hr_model` on a multisport parent fitted one model across sports (with native, bike-only power one file got five segments), so it is now skipped there.

## Changes from code review
- `cadence_lock` runs for runs and walks only; elsewhere it is listed in `skipped`.
- `hr_model` neither fits nor flags the first 120 s.
- `hr_model` is skipped on a multisport session (its legs are checked on their own).
- The pooled fit takes the target's intercept as a median, and excludes duplicate recordings.
- Reference disagreement for heartrate is a fixed 15 bpm, no longer 3 x `toleranceBpm`.
- A spike that widens a segment lowers `referenceConfirmed` if the spike is unconfirmed.
- Patching never writes a null; `segments="flagged"` with a reference patches confirmed segments only.

## Known limitations
- A level lock cannot tell a real HR that happens to sit at the step rate from a lock. The `kinds[]` list shows whether B agrees, and the user decides.
- The model assumes roughly steady conditions. Heat drift beyond linear, or long descents, can give false positives. RMSE, R² and `fit_source` are shown so the fit can be judged.
- Level lock uses a single multiplier per activity (whichever explains more seconds). A device that switched between ×1 and ×2 mid-activity would only have one of them flagged.
- Thresholds are educated guesses, tuned only against synthetic fixtures so far. Expect a tuning pass against real data.

## Verification
- `cd backend_java && ./gradlew unitTest && ./gradlew integrationTest`, `pytest backend/activities`, `cd frontend && npm test`.
- `docker compose up -d --build` before any manual browser check.
- Staging MCP: `detect_stream_flags(act_8qqwz4grl6kdfa, heartrate, kind=all)`. Expect a lock at ≈ [30, 900] with `kinds` including `cadence_lock` and `hr_model`, and a spike at ≈ 870.
