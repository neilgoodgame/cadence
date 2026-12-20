"""Issue #690: per-part component tracking, mirroring backend_java
V117__component_tracking.sql.

Components become athlete-owned parts with a type, brand and hours/ride counters, and
their bike fitting moves to component_installation rows so a part can follow its athlete
from bike to bike. Totals are kept in sync with linked activities by gear/mileage.py from
here on, on exactly the bike-change paths (#689/PR #707 invariant). No total is recomputed
by this migration: existing km values are user-entered or import-carried baselines and are
kept as-is; new installations start their tracking window at the migration date (we don't
know the real fitting date, per #690), and components created through the API afterwards
backfill from the window.

Installation-window rules (no-overlap per component, one-open-per-component beyond the
partial unique constraint below, one-component-per-type-per-bike) are enforced in the
service layer; the partial unique constraint here only hard-guarantees the one-open case.
"""

from django.db import migrations, models
from django.utils import timezone


def backfill_component_ownership(apps, schema_editor):
    """Every existing component keeps its (legacy) identity as type 'other', gains an
    athlete via its bike, and gets one open installation fitted to its current bike from
    the migration date - the bike_id column is dropped below, so this must run first."""
    Component = apps.get_model("gear", "Component")
    ComponentInstallation = apps.get_model("gear", "ComponentInstallation")
    Bike = apps.get_model("gear", "Bike")

    today = timezone.now().date()
    bike_athlete = dict(Bike.objects.values_list("id", "athlete_id"))
    components = list(Component.objects.all())
    if not components:
        return
    installations = []
    for component in components:
        # The old NOT NULL bike_id chain guaranteed every component had exactly one bike,
        # so every row below gains an athlete; unfitted parts (athlete set, no
        # installation) are the new normal from here on.
        component.athlete_id = bike_athlete.get(component.bike_id)
        installations.append(
            ComponentInstallation(component_id=component.pk, bike_id=component.bike_id, installed_on=today)
        )
    Component.objects.bulk_update(components, ["athlete_id"], batch_size=500)
    ComponentInstallation.objects.bulk_create(installations, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("gear", "0006_backfill_bike_hours_rides"),
        ("accounts", "0026_user_best_effort_top_n_power_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="component",
            name="type",
            field=models.CharField(
                choices=[
                    ("chain", "chain"),
                    ("cassette", "cassette"),
                    ("chainrings", "chainrings"),
                    ("tyre_front", "tyre_front"),
                    ("tyre_rear", "tyre_rear"),
                    ("inner_tube", "inner_tube"),
                    ("tubeless_sealant", "tubeless_sealant"),
                    ("brake_pads", "brake_pads"),
                    ("brake_rotors", "brake_rotors"),
                    ("brake_fluid", "brake_fluid"),
                    ("bar_tape", "bar_tape"),
                    ("cables_housing", "cables_housing"),
                    ("bottom_bracket", "bottom_bracket"),
                    ("jockey_wheels", "jockey_wheels"),
                    ("headset", "headset"),
                    ("hubs_bearings", "hubs_bearings"),
                    ("saddle", "saddle"),
                    ("pedals", "pedals"),
                    ("wheelset", "wheelset"),
                    ("power_meter", "power_meter"),
                    ("other", "other"),
                ],
                default="other",
                max_length=20,
                blank=True,
            ),
        ),
        migrations.AddField(
            model_name="component",
            name="brand",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="component",
            name="hours",
            field=models.FloatField(default=0),
        ),
        migrations.AddField(
            model_name="component",
            name="rides",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="component",
            name="limit_hours",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="component",
            name="limit_days",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="component",
            name="retired_on",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="component",
            name="limit_km",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="component",
            name="name",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="component",
            name="athlete",
            field=models.ForeignKey(
                null=True,
                on_delete=models.CASCADE,
                related_name="components",
                to="accounts.user",
            ),
        ),
        migrations.CreateModel(
            name="ComponentInstallation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("installed_on", models.DateField()),
                ("removed_on", models.DateField(blank=True, null=True)),
                (
                    "bike",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="component_installations",
                        to="gear.bike",
                    ),
                ),
                (
                    "component",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="installations",
                        to="gear.component",
                    ),
                ),
            ],
        ),
        # Django auto-creates the component_id/bike_id FK indexes with the table (the
        # idx_installation_* indexes in backend_java's V117). The partial unique constraint
        # is added before the data migration below (every existing component gets exactly
        # one open window, so nothing can violate it).
        migrations.AddConstraint(
            model_name="componentinstallation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("removed_on__isnull", True)),
                fields=("component",),
                name="uq_one_open_installation",
            ),
        ),
        migrations.RunPython(backfill_component_ownership, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="component",
            name="athlete",
            field=models.ForeignKey(
                on_delete=models.CASCADE,
                related_name="components",
                to="accounts.user",
            ),
        ),
        migrations.RemoveField(
            model_name="component",
            name="bike",
        ),
        migrations.AddConstraint(
            model_name="component",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("type__in", [
                        "chain", "cassette", "chainrings", "tyre_front", "tyre_rear", "inner_tube",
                        "tubeless_sealant", "brake_pads", "brake_rotors", "brake_fluid", "bar_tape",
                        "cables_housing", "bottom_bracket", "jockey_wheels", "headset", "hubs_bearings",
                        "saddle", "pedals", "wheelset", "power_meter", "other",
                    ])
                ),
                name="component_type_check",
            ),
        ),
    ]
