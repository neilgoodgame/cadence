-- Issue #636 part 3: StreamPatch gains clean_stream's interpolate/model modes. A from_source
-- patch keeps its source FK (still no ON DELETE, so that source stays protected); the other modes
-- reference no source. Mirrors Django migration 0038_streampatch_modes.
ALTER TABLE stream_patch ALTER COLUMN from_source_id DROP NOT NULL;
ALTER TABLE stream_patch ADD COLUMN mode varchar(20) NOT NULL DEFAULT 'from_source';
ALTER TABLE stream_patch ADD COLUMN params jsonb;
ALTER TABLE stream_patch ADD CONSTRAINT stream_patch_source_matches_mode
  CHECK ((mode = 'from_source') = (from_source_id IS NOT NULL));
