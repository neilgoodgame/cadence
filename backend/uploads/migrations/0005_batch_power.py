from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("uploads", "0004_upload_on_overlap")]
    operations = [
        migrations.AddField(model_name="uploadbatch", name="initial_ftp", field=models.IntegerField(null=True)),
        migrations.AddField(model_name="uploadbatch", name="initial_run_power", field=models.IntegerField(null=True)),
    ]
