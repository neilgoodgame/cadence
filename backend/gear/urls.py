from django.urls import path

from .views import (
    BikeComponentCreateView,
    BikeDetailView,
    BikeListCreateView,
    ComponentDetailView,
    ComponentListView,
    ComponentServiceView,
    ComponentTypesView,
    ShoeCatalogView,
    ShoeDetailView,
    ShoeImportView,
    ShoeListCreateView,
    ShoePhotoDetailView,
    ShoePhotoImageView,
    ShoePhotoListCreateView,
)

urlpatterns = [
    path("v1/gear/bikes", BikeListCreateView.as_view(), name="gear-bike-list"),
    path("v1/gear/bikes/<str:id>", BikeDetailView.as_view(), name="gear-bike-detail"),
    path("v1/gear/components", ComponentListView.as_view(), name="gear-component-list"),
    # Issue #690: the suggested-limit prefills, served as shared server data (#690's own
    # requirement - no front-end copy of the ComponentTypes table).
    path("v1/gear/component-types", ComponentTypesView.as_view(), name="gear-component-types"),
    path("v1/gear/bikes/<str:id>/components", BikeComponentCreateView.as_view(), name="gear-bike-component-create"),
    path("v1/gear/components/<str:id>", ComponentDetailView.as_view(), name="gear-component-detail"),
    path("v1/gear/components/<str:id>/service", ComponentServiceView.as_view(), name="gear-component-service"),
    path("v1/gear/shoes", ShoeListCreateView.as_view(), name="gear-shoe-list"),
    # Must come before the <str:id> pattern below, or a POST here would instead match
    # ShoeDetailView with id="import" (defines no post(), so it'd 405).
    path("v1/gear/shoes/import", ShoeImportView.as_view(), name="gear-shoe-import"),
    path("v1/gear/shoes/<str:id>", ShoeDetailView.as_view(), name="gear-shoe-detail"),
    path("v1/gear/shoes/<str:id>/photos", ShoePhotoListCreateView.as_view(), name="gear-shoe-photo-list"),
    path("v1/gear/shoe-photos/<str:id>", ShoePhotoDetailView.as_view(), name="gear-shoe-photo-detail"),
    path("v1/gear/shoe-photos/<str:id>/image", ShoePhotoImageView.as_view(), name="gear-shoe-photo-image"),
    path("v1/gear/shoe-catalog", ShoeCatalogView.as_view(), name="gear-shoe-catalog"),
]
