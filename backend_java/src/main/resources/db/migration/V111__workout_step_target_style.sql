-- How to read target_low <> target_high: a start-to-end ramp, or an accepted band. Null when
-- the two are equal or missing. Backfill by sport: existing bike steps are ramps, existing run
-- steps ranges (a descending pair can only be a ramp). New writes follow TargetStyle.resolve.
ALTER TABLE workout_step ADD COLUMN target_style VARCHAR(10)
    CHECK (target_style IN ('ramp', 'range'));

UPDATE workout_step s SET target_style =
    CASE WHEN w.sport = 'bike' OR s.target_low > s.target_high THEN 'ramp' ELSE 'range' END
FROM workout w
WHERE w.id = s.workout_id
  AND s.target_low IS NOT NULL AND s.target_high IS NOT NULL AND s.target_low <> s.target_high;
