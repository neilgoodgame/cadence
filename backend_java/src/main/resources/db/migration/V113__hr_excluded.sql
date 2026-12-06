-- Issue #636 part 3b: a repaired heart-rate second can be kept out of HR-based stats
-- (Record.hr_excluded, set by clean_stream's exclude_from_hr_metrics and cleared on undo), and
-- the patch remembers it did so. Mirrors Django migration 0039_hr_excluded.
ALTER TABLE record ADD COLUMN hr_excluded boolean NOT NULL DEFAULT false;
ALTER TABLE stream_patch ADD COLUMN exclude_from_hr_metrics boolean NOT NULL DEFAULT false;

-- V112 left a DEFAULT on stream_patch.mode that Django's AddField drops after backfilling; every
-- writer sets mode explicitly, so align the shape.
ALTER TABLE stream_patch ALTER COLUMN mode DROP DEFAULT;
