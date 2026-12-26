from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("athletes", "0013_thresholdrebuildjob")]

    operations = [
        migrations.AddField(
            model_name="thresholdhistory",
            name="is_replay_anchor",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
