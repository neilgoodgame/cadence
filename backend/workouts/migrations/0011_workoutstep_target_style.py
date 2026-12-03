from django.db import migrations, models

# Same backfill as Java's V111: bike steps are ramps, run steps ranges (a descending pair can
# only be a ramp).
BACKFILL = """
UPDATE {step} SET target_style =
    CASE WHEN w.sport = 'bike' OR {step}.target_low > {step}.target_high THEN 'ramp' ELSE 'range' END
FROM {workout} w
WHERE w.id = {step}.workout_id
  AND {step}.target_low IS NOT NULL AND {step}.target_high IS NOT NULL
  AND {step}.target_low <> {step}.target_high
"""


def backfill(apps, schema_editor):
    step = apps.get_model("workouts", "WorkoutStep")._meta.db_table
    workout = apps.get_model("workouts", "Workout")._meta.db_table
    schema_editor.execute(BACKFILL.format(step=step, workout=workout))


class Migration(migrations.Migration):
    dependencies = [("workouts", "0010_workouttag_shared_catalog")]

    operations = [
        migrations.AddField(
            model_name="workoutstep",
            name="target_style",
            field=models.CharField(
                blank=True, choices=[("ramp", "Ramp"), ("range", "Range")], max_length=10, null=True
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="workoutstep",
            constraint=models.CheckConstraint(
                condition=models.Q(("target_style__isnull", True), ("target_style__in", ["ramp", "range"]), _connector="OR"),
                name="workout_step_target_style_valid",
            ),
        ),
    ]
