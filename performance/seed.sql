CREATE EXTENSION pg_stat_statements;
BEGIN;
INSERT INTO activity (id, athlete_id, name, sport, start_date, moving_time, has_gps)
SELECT 'bench-' || n, id, 'Ride ' || n, 'bike',
       timestamptz '2025-12-31 00:00:00+00' - (CASE WHEN n=2 THEN 1 ELSE n END)*interval '1 day',
       CASE WHEN n=1 THEN 21600 ELSE 3600 END, n<=2
FROM users CROSS JOIN generate_series(1,2000) n WHERE email='a@example.invalid';
INSERT INTO activity (id, athlete_id, name, sport, start_date, moving_time)
SELECT 'other', id, 'Other', 'run', '2026-01-01', 600 FROM users WHERE email='b@example.invalid';
UPDATE activity SET primary_activity_id='bench-3', start_date='2025-12-28' WHERE id='bench-4';
INSERT INTO workout (id, created_by, name, sport)
SELECT 'w-' || n, id, 'Workout ' || n, 'bike'
FROM users CROSS JOIN generate_series(1,500) n WHERE email='a@example.invalid';
INSERT INTO threshold_history (athlete_id, field, value_numeric, source_activity_id, effective_from, current_from)
SELECT athlete_id, 'ftp', 225, id, start_date::date, start_date::date FROM activity WHERE id='bench-3';
INSERT INTO record (activity_id, ts, t, power, heartrate, hr_excluded, cadence, lat, lng)
SELECT id, start_date+t*interval '1 second', t, 150+t%100, 110+t%40, t%113=0, 75+t%20,
       CASE WHEN t%17<>0 THEN 50.0 END, CASE WHEN t%17<>0 THEN 1.0 END
FROM activity CROSS JOIN LATERAL generate_series(0,moving_time-1) t
WHERE id IN ('bench-1','bench-2','bench-400','bench-800');
COMMIT;
ANALYZE;
