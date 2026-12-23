from asgiref.sync import async_to_sync
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.settings import api_settings

from chord_metadata_service.authz.viewset import BentoAuthzScopedModelViewSet
from chord_metadata_service.chord.data_types import DATA_TYPE_PHENOPACKET
from chord_metadata_service.discovery.scope import get_request_discovery_scope
from chord_metadata_service.restapi.api_renderers import PhenopacketsRenderer
from chord_metadata_service.restapi.pagination import LargeResultsSetPagination

from .filters import ResourceFilter
from .models import Resource
from .serializers import ResourceSerializer


@extend_schema_view(
    list=extend_schema(description="List resources."),
    create=extend_schema(description="Create a resource."),
    retrieve=extend_schema(description="Retrieve a resource by ID."),
    update=extend_schema(description="Replace a resource by ID."),
    partial_update=extend_schema(description="Partially update a resource by ID."),
    destroy=extend_schema(description="Delete a resource by ID."),
)
class ResourceViewSet(BentoAuthzScopedModelViewSet):
    data_type = DATA_TYPE_PHENOPACKET

    serializer_class = ResourceSerializer
    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, PhenopacketsRenderer)
    pagination_class = LargeResultsSetPagination
    filter_backends = [DjangoFilterBackend]
    filterset_class = ResourceFilter

    @async_to_sync
    async def get_queryset(self):
        return Resource.get_model_scoped_queryset(await get_request_discovery_scope(self.request)).order_by("id")
