-- Older measured rows may have come from upload snapshots. Only a replay can verify them.
ALTER TABLE threshold_history ADD COLUMN is_replay_anchor BOOLEAN NOT NULL DEFAULT FALSE;
