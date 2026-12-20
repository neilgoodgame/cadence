from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("activities", "0039_hr_excluded")]

    operations = [
        migrations.RunSQL(
            sql="""
-- Keep the expression identical to the overlap query. Use UTC wall time so
-- elapsed seconds are independent of session time zone and DST transitions.
-- Non-positive durations have an empty range, including malformed legacy rows.
SET LOCAL lock_timeout = '3s';
CREATE INDEX idx_activity_recording_span ON activities_activity USING gist (
    tsrange(start_date AT TIME ZONE 'UTC',
        (start_date AT TIME ZONE 'UTC') + GREATEST(COALESCE(elapsed_seconds, moving_time), 0) * interval '1 second',
        '[)')
);
""",
            reverse_sql="DROP INDEX idx_activity_recording_span",
        ),
    ]
