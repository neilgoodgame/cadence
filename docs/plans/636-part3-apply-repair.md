# #636 Part 3: Apply repair + undo

Part 3 of 3 for issue #636: [detect](636-part1-detection.md) → [propose](636-part2-repair-proposal.md) → **apply**.
This part writes data. It depends on Part 2's proposal function.

## Approach (from #636 §2-3, unchanged)
- **Interpolate, don't null.** Every windowed stat zero-fills nulls: duration curves, power/HR best efforts and durability in `processing.py`. Nulling a 220 bpm spike would insert 0 bpm into the HR windows.
- Write the proposed values into `Record` rows, then run the existing recompute cascade, so every stat self-heals without changes to stats code:
  - Python: `recompute_after_merge` in `backend/activities/activity_post_processing.py:109`.
  - Java: the `postProcessingService` path that `ActivityStreamPatchService` already uses.
- **Reuse `StreamPatch`.** One table keeps the "no overlapping active patch on activity+field" rule and the order-independent undo across all modes.

## Schema
Flyway `V112__stream_patch_modes.sql` (V111 is taken on main; use the next free number when writing it) and Django `backend/activities/migrations/0038_streampatch_modes.py`. The two must describe the same Postgres shape.

```sql
ALTER TABLE stream_patch ALTER COLUMN from_source_id DROP NOT NULL;   -- FK stays, no ON DELETE (PROTECT) for non-null
ALTER TABLE stream_patch ADD COLUMN mode varchar(20) NOT NULL DEFAULT 'from_source';  -- from_source | interpolate | model
ALTER TABLE stream_patch ADD COLUMN params jsonb;                    -- detector params + model fit + method actually used
ALTER TABLE stream_patch ADD COLUMN exclude_from_hr_metrics boolean NOT NULL DEFAULT false;
ALTER TABLE stream_patch ADD CONSTRAINT stream_patch_source_matches_mode
  CHECK ((mode = 'from_source') = (from_source_id IS NOT NULL));
```

- Update `StreamPatch.java` and the `StreamPatch` model in `models.py`.
- Revise the Javadoc and docstring: the delete-blocking note applies only to `mode = 'from_source'`.
- Under `auto`, each segment can resolve to a different method. Store `mode` as the dominant method, and keep the per-segment method in `params.segments[].methodUsed`.

## API
`POST v1/activities/<id>/streams/clean` takes Part 2's body plus:

| Field | Default | Notes |
|---|---|---|
| `preview` | false (REST) / true (MCP) | same convention as patch |
| `excludeFromHrMetrics` | false | see Part 3b |

- The service is `backend/activities/stream_clean_service.py` / `ActivityStreamCleanService.java`.
- **Recompute, don't trust the client.** The service calls Part 2's `propose(...)` again server-side with the same inputs and writes exactly what it returns. The applied `segments`, `methodUsed` and `proposed` stats are echoed back. When the caller passes the `proposalStats` it reviewed and they differ, return 409 "data changed since proposal".
- Guardrails reused from `ActivityStreamPatchService` / `stream_patch_service.py`:
  - the 3600 s cap;
  - overlap rejection against any active patch of *any* mode;
  - the per-activity advisory lock;
  - preview via transaction rollback (`StreamPatchPreviewRollbackSignal`);
  - the `previousValues` snapshot.
- `streams/unpatch` (`urls.py:97`, `ActivityWriteTools.java:356`) branches on `mode`. Restore is the same `previousValues` write for every mode. The `from_source` checks are skipped when it is null.
- New `GET v1/activities/<id>/streams/patches` → `[{id, field, mode, segments, excludeFromHrMetrics, createdAt, undoneAt}]`. Undo then survives a UI remount, and an MCP client can verify state across sessions.
- `openapi.yaml`: `streams/clean`, `streams/patches`, and the new fields on the patch schema (~line 6717).

## Part 3b: `excludeFromHrMetrics` (optional; may land separately)
The user wants the option to keep repaired seconds out of HR-based metrics, even after filling them.

- Add `hr_excluded boolean NOT NULL DEFAULT false` on `Record` (same migrations as above, or a follow-up V113/0039).
- The flag is set on the patched seconds at apply time and cleared on unpatch, with the prior values kept in `previousValues`.
- **Only HR-derived stats honour it:** avg/max HR, time in HR zones, TRIMP/hrTSS, HR duration curves and best efforts, and decoupling.
  - These live in `processing.py`, `DerivedStatsRecomputeService.java`, `TssRecomputeService.java` and the curve/best-effort calculators in both stacks.
  - Excluded seconds are *skipped*, not zero-filled. Windows that span them do not count as valid windows.
  - Power stats ignore the flag.
- **Risk:** this is the one place that changes stats code in both stacks, which #636 deliberately avoided. Land it after Part 3a is proven, with the integration test below as the guard.

## MCP (both backends; register scopes in `backend_java/.../mcp/dispatch/McpToolAuthorizer.java`)
- `clean_stream(activityId, field, segments, kind?, params?, method?, excludeFromHrMetrics?, preview=true)`: write scope.
- `list_stream_patches(activityId, field?)`: read scope.
- `unpatch_stream`: unchanged signature, now works for every mode.
- The `patch_stream` description points single-source callers to `clean_stream`.

## Frontend (`StreamFlagsCard.tsx`)
- After "Propose fix": an **Apply** button with an "Exclude from HR metrics" checkbox. Apply runs a preview call first, then a commit.
- An applied segment shows its mode and an **Undo** button. The list comes from `GET streams/patches`, which replaces the session-only state described in the card's header comment.
- On commit or undo, invalidate the activity, streams, curves, best-efforts and zones query keys so stats refresh in place.

## Tests
- **Integration, both backends:**
  1. Seed an activity with a locked block and a spike.
  2. Clean with `auto`.
  3. Assert that avg/max HR, the HR curve and best efforts change as expected.
  4. Unpatch, then assert byte-identical `Record` values and the original stats.
  This is also the falsification test for the `recompute_after_merge` assumption in #636.
- Preview leaves the DB untouched.
- Overlap rejection across modes: a `from_source` patch then an `interpolate` patch over the same seconds → 409.
- `mode = 'from_source'` with a null source, and the opposite case, are both rejected (validation, plus the DB CHECK).
- `proposalStats` mismatch → 409.
- 3b: `excludeFromHrMetrics` changes HR stats but not power stats, and unpatch restores both.
- MCP tools: preview default, scopes, and the listing.
- Give every new test class unique fixture prefixes, and do a fresh `./gradlew integrationTest` run.

## Verification
- `cd backend_java && ./gradlew unitTest && ./gradlew integrationTest`, `pytest backend/activities`, `cd frontend && npm test && npm run build`.
- Run `docker compose up -d --build` locally, then the full detect → propose → apply → undo flow in the browser.
- Staging, **only with the user's OK**: `clean_stream(act_8qqwz4grl6kdfa, heartrate, segments="flagged", kind="all", preview=true)`, review, then `preview=false`. Check that avg HR, zones and HR best efforts updated, and that `list_stream_patches` shows the patch.

## Part 3a as built
Landed: schema (Flyway `V112__stream_patch_modes.sql`, Django `0038_streampatch_modes`), `POST streams/clean`, `GET streams/patches`, MCP `clean_stream` / `list_stream_patches`, and the Apply / Undo UI, in both backends. Differences from the plan above:
- **No `excludeFromHrMetrics` yet.** Part 3b changes stats code in both stacks, so it is left for its own PR. The request has no such field and `Record` has no `hr_excluded`.
- **Apply sends `proposal_stats` instead of running a preview first.** The "Propose fix" panel already shows what would be written, so Apply commits straight away and sends the stats of the proposal on screen. The server recomputes the values and returns 409 if the stats differ, which also catches the data changing while the panel was open. `preview` still exists on the endpoint (and defaults to true for MCP).
- **`proposal_stats`** is a list of `{mean_delta, max_abs_delta}`, one per segment in time order, compared for exact equality.
- **`params`** stores `method`, `interpolate_max_s`, the detector thresholds sent (`flag_params`), the HR model fit and each segment's `method_used` / `fallback`. `mode` is the method that filled the most seconds, with a tie going to `interpolate`.
- **`unpatch` needed no code change.** It already restored `previous_values` without touching `from_source`; only its documentation changed.
- **`previous_values`** holds the current value at every second that has a `Record` row; a second with no row is never written, so undo is byte-identical.
- **Locking:** the advisory lock is taken before the proposal's own overlap check, in the same transaction as the write.
- **Java rollback signal:** `StreamPatchPreviewRollbackSignal` now carries any result type, so `cleanStream` reuses it.
- **UI:** the card's applied rows come from `GET streams/patches` (active patches for the field) in place of session state, so Undo survives a reload. After a write it invalidates the activity, chart, curve, sections and best-efforts queries.

## Verification done (3a)
- Django: full suite (1859), ruff, no migration drift. Java: unit and integration suites. Frontend: `tsc -b`, lint, 374 tests.
- The round trip is checked in both backends: clean, `max_hr` recomputed (200 → 130), unpatch, records identical and `max_hr` 200 again.
- Not yet checked: the flow in a browser against the rebuilt local backend, and staging (needs a deploy and your OK).

## Part 3b as built
Landed: `Record.hr_excluded`, `StreamPatch.exclude_from_hr_metrics`, the `exclude_from_hr_metrics` request field (heartrate only; 400 for power), the checkbox on the card, and the `V113` default alignment, in both stacks. Flyway `V113__hr_excluded.sql` and Django `0039_hr_excluded` (`db_default=False`, so the database keeps the `DEFAULT false` and the two shapes match). `V113` also drops the `DEFAULT 'from_source'` that `V112` left on `stream_patch.mode`, to match Django.

How the flag is honoured: one mask at each place that reads heart rate for a stat. Excluded seconds become `null`, which avg/max HR, time in zone, TRIMP, HR-based TSS and the intensity histogram already skip. Decoupling gets the same masked series.
- Python: `uploads.processing.hr_series_for` (and the masked loaders in `backfill_extended_stats` and `compute_decoupling_and_durability_for_activity`), plus `activity_post_processing`, `athletes.tasks`, `athletes.views` (curve backfill), `threshold_history` (re-rate) and `intensity_histogram`.
- Java: `Record#getHeartrateForStats` and `RecordRepository.PowerHeartrate#getHeartrateForStats` at the six places that load an HR series (`DerivedStatsRecomputeService`, `TssRecomputeService`, `ActivityDecouplingService`, `DurationCurveRecomputeService`, `BestEffortRecomputeService`, `ActivityIntensityHistogramService`).

Curves and best efforts need more than a null, because they zero-fill nulls today. Both stacks take an `excluded` mask: a window that contains an excluded second is skipped, and if none is left there is no point or effort. The curve's final whole-activity point is the mean of the seconds that remain (it is the activity's average, so it follows avg HR), rather than being dropped.

Clearing the flag: unpatch clears it on the patch's seconds. Replacing the heart-rate stream wholesale (primary-source swap, overwrite merge) ends every active heartrate patch at once, so every flag is cleared with it (`StreamPatch.invalidate_active_for_field` in Django; `RecordRepository.clearHrExcluded` plus `setRecordFieldValue` resetting the flag in Java). Only an excluding patch ever sets a flag, so there is nothing else to preserve.

Not covered: per-lap and per-split average HR (`splits.py`, `ActivitySplitsService`, `LapDerivationService`), which are descriptive displays of what the stream contains, not stats the athlete asked to keep clean; and the stream/charts, which still show the filled values. Say so if either should skip excluded seconds too.

Verification: Django full suite (1869), Java unit and integration, `tsc -b`, lint, and 376 frontend tests. New tests in both stacks check that excluding changes the 60 s HR best (150.0 when filled, 141.7 when the touching windows are skipped), avg HR follows the remaining seconds, power stats are identical, undo restores records, avg/max HR and the curve, preview flags nothing, and a primary-source swap clears the flag. Not yet checked: a browser run against the rebuilt local backend, and staging.
