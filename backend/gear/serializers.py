from rest_framework import serializers

from .models import Bike, Component, ServiceRecord, Shoe, ShoePhoto


def _installations_as_dicts(component: Component) -> list[dict]:
    """The component's whole fitting history, oldest first - the source of truth for which
    bike it was on on any given day (the list view prefetches installations in this order;
    a single-component response queries here once). Dates are emitted as ISO strings to
    match backend_java's wire shape and to keep the export file's JSON encoding simple."""
    return [
        {
            "bike_id": installation.bike_id,
            "installed_on": installation.installed_on.isoformat(),
            "removed_on": installation.removed_on.isoformat() if installation.removed_on else None,
        }
        for installation in component.installations.all()
    ]


class ComponentSerializer(serializers.ModelSerializer):
    # #690 wire shape, identical to backend_java's ComponentResponse record: the old
    # bike_id field is gone - where the part lives comes from current_bike_id/installations.
    current_bike_id = serializers.SerializerMethodField()
    installations = serializers.SerializerMethodField()

    class Meta:
        model = Component
        fields = [
            "id",
            "type",
            "brand",
            "name",
            "model",
            "km",
            "hours",
            "rides",
            "limit_km",
            "limit_hours",
            "limit_days",
            "retired_on",
            "current_bike_id",
            "installations",
        ]

    def get_current_bike_id(self, obj: Component) -> str | None:
        # The open installation's bike (there is at most one, hard-guaranteed by the
        # partial unique constraint); None when unfitted or retired.
        current = None
        for installation in obj.installations.all():
            if installation.removed_on is None:
                current = installation.bike_id
        return current

    def get_installations(self, obj: Component) -> list[dict]:
        return _installations_as_dicts(obj)


class ComponentCreateSerializer(serializers.Serializer):
    # Body for POST /v1/gear/components and the bikes/{bikeId}/components shortcut (issue
    # #690). A part can be created unfitted (no bike_id) or fitted: bike_id + installed_on
    # create its first installation window; installed_on defaults to today when bike_id is
    # given. A past installed_on backfills the part's totals from the rides on that bike
    # since then. Limits left null stay unset (the per-type suggestions are prefills).
    # `type` is validated by the view against COMPONENT_TYPE_VALUES ("" and null mean
    # "other"), not by the serializer, to keep the error message parity with Java.
    name = serializers.CharField(required=False, allow_blank=True)
    type = serializers.CharField(required=False, allow_blank=True)
    brand = serializers.CharField(required=False, allow_blank=True)
    model = serializers.CharField(required=False, allow_blank=True)
    km = serializers.IntegerField(required=False)
    limit_km = serializers.IntegerField(required=False, allow_null=True)
    limit_hours = serializers.FloatField(required=False, allow_null=True)
    limit_days = serializers.IntegerField(required=False, allow_null=True)
    bike_id = serializers.CharField(required=False, allow_blank=True)
    installed_on = serializers.DateField(required=False)


class ComponentUpdateSerializer(serializers.Serializer):
    # PATCH body, snake_case on the wire. installed_on edits the CURRENT installation's
    # fitting date (re-running its totals over the new window); retired_on closes it (end
    # of life). Moving a part between bikes is #695, not this. A null value means "not
    # provided" (Java parity - its record fields simply being absent); `type` is accepted
    # and ignored, exactly like backend_java, which declares it in ComponentUpdateRequest
    # but never reads it in updateComponent.
    name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    brand = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    model = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    km = serializers.IntegerField(required=False, allow_null=True)
    limit_km = serializers.IntegerField(required=False, allow_null=True)
    limit_hours = serializers.FloatField(required=False, allow_null=True)
    limit_days = serializers.IntegerField(required=False, allow_null=True)
    installed_on = serializers.DateField(required=False, allow_null=True)
    retired_on = serializers.DateField(required=False, allow_null=True)


class BikeSerializer(serializers.ModelSerializer):
    components = serializers.SerializerMethodField()

    class Meta:
        model = Bike
        fields = ["id", "athlete_id", "name", "kind", "groupset", "distance_km", "hours", "rides", "components"]
        read_only_fields = ["id", "athlete_id", "hours", "rides", "components"]

    def get_components(self, obj: Bike) -> int:
        # #690: "components on this bike" now means "open installation on this bike" - a
        # part that moved away or was retired stops counting, which is the point of the
        # change. One count query per bike, same query shape as backend_java's
        # countByBikeIdAndRemovedOnIsNull.
        return obj.component_installations.filter(removed_on__isnull=True).count()


class BikeDetailSerializer(BikeSerializer):
    components = serializers.SerializerMethodField()

    class Meta(BikeSerializer.Meta):
        fields = BikeSerializer.Meta.fields

    def get_components(self, obj: Bike) -> list:
        # The parts on this bike are the ones with an OPEN installation here now (Java:
        # findByBikeIdAndRemovedOnIsNull -> toComponentResponse(component)); at most one
        # open window per component, so no component can appear twice. Each response also
        # carries the part's full installation history. select_related keeps the walk to
        # one query; the per-component installations read is one query per fitted part,
        # same as Java's one-assembly-per-part toComponentResponse (a bike carries a
        # handful of parts at most).
        installations = (
            obj.component_installations.filter(removed_on__isnull=True).select_related("component").order_by("pk")
        )
        components = [installation.component for installation in installations]
        return ComponentSerializer(components, many=True).data


class BikeCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Bike
        fields = ["name", "kind", "groupset", "distance_km"]
        extra_kwargs = {
            "kind": {"required": False},
            "groupset": {"required": False},
            "distance_km": {"required": False},
        }


class BikeUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Bike
        fields = ["name", "kind", "groupset", "distance_km"]
        extra_kwargs = {field: {"required": False} for field in fields}


class ServiceRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceRecord
        fields = ["id", "component_id", "action", "reset", "note", "date"]
        read_only_fields = ["id", "component_id"]


class ServiceRecordCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceRecord
        fields = ["action", "reset", "note", "date"]
        extra_kwargs = {
            "action": {"required": False},
            "reset": {"required": False},
            "note": {"required": False},
            "date": {"required": False},
        }


class ShoeSerializer(serializers.ModelSerializer):
    manufacturer = serializers.SerializerMethodField()
    model = serializers.SerializerMethodField()
    version = serializers.CharField(source="shoe_model_version.version", read_only=True)

    class Meta:
        model = Shoe
        fields = [
            "id",
            "athlete_id",
            "shoe_model_version_id",
            "manufacturer",
            "model",
            "version",
            "colourway",
            "name",
            "image",
            "role",
            "km",
            "limit_km",
            "since",
        ]
        read_only_fields = ["id", "athlete_id", "since"]

    def get_manufacturer(self, obj: Shoe) -> str:
        return obj.shoe_model_version.shoe_model.manufacturer

    def get_model(self, obj: Shoe) -> str:
        return obj.shoe_model_version.shoe_model.model


class ShoeCreateSerializer(serializers.Serializer):
    shoe_model_version_id = serializers.CharField()
    colourway = serializers.CharField()
    name = serializers.CharField(required=False, allow_blank=False)
    limit_km = serializers.IntegerField(required=False)
    image = serializers.URLField(required=False, allow_null=True)


class ShoeUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Shoe
        fields = ["name", "limit_km", "km", "image", "retired"]
        extra_kwargs = {field: {"required": False} for field in fields}


class ShoeCatalogEntrySerializer(serializers.Serializer):
    shoe_model_version_id = serializers.CharField()
    manufacturer = serializers.CharField()
    model = serializers.CharField()
    version = serializers.CharField()
    display_name = serializers.CharField()


class ShoePhotoSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShoePhoto
        fields = ["id", "shoe_id", "content_type", "taken_on", "km", "notes", "created"]
        read_only_fields = fields


class ShoeModelCreateSerializer(serializers.Serializer):
    manufacturer = serializers.CharField(max_length=150)
    model = serializers.CharField(max_length=150)
    version = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")


class ShoeImportEntrySerializer(serializers.Serializer):
    manufacturer = serializers.CharField(max_length=150)
    model = serializers.CharField(max_length=150)
    version = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    colourway = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    distance_km = serializers.FloatField(required=False, allow_null=True, default=None)


class ShoeImportSerializer(serializers.Serializer):
    entries = ShoeImportEntrySerializer(many=True, allow_empty=False)


class ShoeImportResultSerializer(serializers.Serializer):
    shoes_created = serializers.IntegerField()
    catalog_models_created = serializers.IntegerField()
    catalog_versions_created = serializers.IntegerField()
    skipped_no_catalog_match = serializers.IntegerField()
    skipped_already_in_gear = serializers.IntegerField()
