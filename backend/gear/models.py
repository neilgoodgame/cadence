from django.db import models

from accounts.models import User
from core.models import PrefixedIDModel

from .component_types import COMPONENT_TYPE_CHOICES


class Bike(PrefixedIDModel):
    id_prefix = "bike"

    KIND_CHOICES = [
        ("road", "Road"),
        ("indoor", "Indoor"),
        ("gravel", "Gravel"),
        ("tt", "Time trial"),
    ]

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="bikes")
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, blank=True, default="")
    groupset = models.CharField(max_length=150, blank=True, default="")
    distance_km = models.IntegerField(default=0)
    # Not settable via any documented request body yet — populated by a later
    # upload-pipeline phase. Default to 0 for now.
    hours = models.FloatField(default=0)
    rides = models.IntegerField(default=0)

    def __str__(self) -> str:
        return self.name


class Component(PrefixedIDModel):
    """Issue #690: athlete-owned parts, no longer tied to one bike. A part's bike fittings
    live in ComponentInstallation rows (see below), so it can follow its athlete from bike
    to bike; km/hours/rides stay in sync with the activities on the bike it was on that
    day (gear/mileage.py)."""

    id_prefix = "cmp"

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="components")
    type = models.CharField(max_length=20, choices=COMPONENT_TYPE_CHOICES, blank=True, default="other")
    name = models.CharField(max_length=150, blank=True, default="")
    brand = models.CharField(max_length=150, blank=True, default="")
    km = models.IntegerField(default=0)
    hours = models.FloatField(default=0)
    rides = models.IntegerField(default=0)
    limit_km = models.IntegerField(null=True, blank=True)
    limit_hours = models.FloatField(null=True, blank=True)
    limit_days = models.IntegerField(null=True, blank=True)
    model = models.CharField(max_length=150, blank=True, default="")
    # End of life (#690). Non-null means the part is no longer in service; retiring it is
    # applied together with closing the open installation so window math stays honest.
    retired_on = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(type__in=[choice[0] for choice in COMPONENT_TYPE_CHOICES]),
                name="component_type_check",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name or self.type} ({self.athlete_id})"


class ComponentInstallation(models.Model):
    """One period during which a component was fitted to a bike (issue #690). The
    component's totals track the activities on the bike it was on that day, so ride
    contributions follow the part across bikes through these windows; a ride only counts
    for the bike (and the parts fitted there) it was actually on. Windows never overlap
    per component and there is at most one open (removed_on NULL) window, enforced in the
    service layer and hard-guaranteed for the open case by the partial unique constraint
    below. No Stripe-style id: windows are never addressed as API resources (same
    internal-table convention as backend_java's ComponentInstallation entity)."""

    component = models.ForeignKey(Component, on_delete=models.CASCADE, related_name="installations")
    bike = models.ForeignKey(Bike, on_delete=models.CASCADE, related_name="component_installations")
    installed_on = models.DateField()
    # Null = still fitted. Exclusive upper bound of the window, like the mileage code's
    # "date < removed_on" reading of the issue rule.
    removed_on = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["component"],
                condition=models.Q(removed_on__isnull=True),
                name="uq_one_open_installation",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.component_id} on {self.bike_id} from {self.installed_on}"


class ServiceRecord(PrefixedIDModel):
    id_prefix = "svc"

    ACTION_CHOICES = [
        ("replaced", "Replaced"),
        ("cleaned", "Cleaned"),
        ("inspected", "Inspected"),
        ("adjusted", "Adjusted"),
    ]

    component = models.ForeignKey(Component, on_delete=models.CASCADE, related_name="service_records")
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, blank=True, default="")
    reset = models.BooleanField(default=True)
    note = models.CharField(max_length=500, blank=True, default="")
    date = models.DateField()

    def __str__(self) -> str:
        return f"{self.component_id} {self.action} {self.date}"


class ShoeModel(PrefixedIDModel):
    """Catalog entry — a manufacturer + product line. Not athlete-owned."""

    id_prefix = "sm"

    manufacturer = models.CharField(max_length=150)
    model = models.CharField(max_length=150)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_shoe_models",
    )

    def __str__(self) -> str:
        return f"{self.manufacturer} {self.model}"


class ShoeModelVersion(PrefixedIDModel):
    """Catalog entry — a generation of a shoe model. Not athlete-owned."""

    id_prefix = "smv"

    shoe_model = models.ForeignKey(ShoeModel, on_delete=models.CASCADE, related_name="versions")
    version = models.CharField(max_length=50, blank=True, default="")

    def __str__(self) -> str:
        return f"{self.shoe_model} {self.version}"


class Shoe(PrefixedIDModel):
    id_prefix = "shoe"

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="shoes")
    shoe_model_version = models.ForeignKey(ShoeModelVersion, on_delete=models.PROTECT, related_name="shoes")
    colourway = models.CharField(max_length=150, blank=True, default="")
    name = models.CharField(max_length=200)
    image = models.URLField(null=True, blank=True)  # noqa: DJ001 -- API contract treats absent image as null, not ""
    role = models.CharField(max_length=150, blank=True, default="")
    km = models.IntegerField(default=0)
    limit_km = models.IntegerField(default=0)
    since = models.DateField(auto_now_add=True)
    # Soft-archive flag — accepted on write but excluded from the response schema.
    retired = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["athlete", "name"], name="unique_athlete_shoe_name"),
        ]

    def __str__(self) -> str:
        return self.name


class ShoePhoto(PrefixedIDModel):
    """A dated photo of a shoe's wear - typically the sole, to track tread degradation
    visually alongside its recorded km. Stored as a blob directly in Postgres rather than
    object storage - this app has no existing file-upload-and-serve infrastructure to build
    on, and at the realistic scale here (a handful of athletes, a few photos per shoe) the
    size cost is negligible. MAX_IMAGE_BYTES in views.py bounds growth per photo.
    """

    id_prefix = "shph"

    shoe = models.ForeignKey(Shoe, on_delete=models.CASCADE, related_name="photos")
    image = models.BinaryField()
    content_type = models.CharField(max_length=100)
    taken_on = models.DateField()
    # The shoe's own km at the moment this photo was taken - distinct from Shoe.km (the
    # shoe's current total), which keeps moving after the photo was taken.
    km = models.IntegerField()
    # e.g. "outsole wear starting on lateral heel" - freeform, optional.
    notes = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["taken_on", "created"]

    def __str__(self) -> str:
        return f"{self.shoe_id} photo @ {self.taken_on}"
