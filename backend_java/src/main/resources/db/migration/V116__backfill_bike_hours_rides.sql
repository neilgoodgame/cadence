-- Issue #689: bike hours/rides become live fields, kept in sync with linked activities from
-- now on by GearMileageService. One-off backfill: recompute them from the activities
-- currently linked to each bike, excluding duplicate-marked ones (their mileage was already
-- backed out of the gear totals when they were marked, #498). Both fields were never
-- writable through any API, so any stored values are defaults or seed data - a recompute can
-- only make them true.
-- Hours use moving_time, falling back to elapsed_seconds when it is 0/NULL (the
-- Activity.gearTimeSeconds rule), rounded to centi-hours per activity so the backfilled value
-- matches what the incremental per-activity deltas would have produced, and delete-all's
-- aggregated backout can still cancel against it.
UPDATE bike b
SET hours = s.hours,
    rides = s.rides
FROM (
    SELECT a.bike_id,
           ROUND(SUM(ROUND(GREATEST(CASE WHEN a.moving_time > 0 THEN a.moving_time
                                          ELSE COALESCE(a.elapsed_seconds, 0) END, 0) / 3600.0, 2))::numeric, 2)::double precision AS hours,
           COUNT(*)::int AS rides
    FROM activity a
    WHERE a.bike_id IS NOT NULL
      AND a.primary_activity_id IS NULL
    GROUP BY a.bike_id
) s
WHERE b.id = s.bike_id;
