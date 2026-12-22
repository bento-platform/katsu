from asgiref.sync import async_to_sync
from bento_lib.auth.permissions import P_QUERY_DATA
from django.db.models import F
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema, extend_schema_view, inline_serializer
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.request import Request as DrfRequest
from rest_framework.response import Response
from rest_framework.settings import api_settings

from chord_metadata_service.authz.permissions import BentoAllowAny
from chord_metadata_service.authz.viewset import BentoAuthzScopedModelGenericListViewSet, BentoAuthzScopedModelViewSet
from chord_metadata_service.chord.data_types import DATA_TYPE_PHENOPACKET
from chord_metadata_service.discovery.scope import get_request_discovery_scope
from chord_metadata_service.phenopackets.schemas import PHENOPACKET_SCHEMA, phenopacket_base_uri, phenopacket_resolver
from chord_metadata_service.restapi.api_renderers import (
    BiosamplesCSVRenderer,
    IndividualBentoSearchRenderer,
    PhenopacketsRenderer,
    csv_fields_error_response,
)
from chord_metadata_service.restapi.constants import MODEL_ID_PATTERN
from chord_metadata_service.restapi.negociation import FormatInPostContentNegotiation
from chord_metadata_service.restapi.pagination import BatchResultsSetPagination, LargeResultsSetPagination

from . import filters as f
from . import models as m
from . import serializers as s


class PhenopacketsModelViewSet(BentoAuthzScopedModelViewSet):
    data_type = DATA_TYPE_PHENOPACKET

    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, PhenopacketsRenderer)
    pagination_class = LargeResultsSetPagination


BIOSAMPLE_PREFETCH = (
    "phenotypic_features",
    "experiments",
    "experiments__experiment_results",
    "experiments__instrument",
)

BIOSAMPLE_SELECT_REL = (
    "individual",
    "derived_from_id",
    "location_collected",
)


@extend_schema_view(
    list=extend_schema(description="List biosamples."),
    create=extend_schema(description="Create a biosample."),
    retrieve=extend_schema(description="Retrieve a biosample by ID."),
    update=extend_schema(description="Replace a biosample by ID."),
    partial_update=extend_schema(description="Partially update a biosample by ID."),
    destroy=extend_schema(description="Delete a biosample by ID."),
)
class BiosampleViewSet(PhenopacketsModelViewSet):
    serializer_class = s.BiosampleSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = f.BiosampleFilter
    lookup_value_regex = MODEL_ID_PATTERN

    # required to have discovery-scope-enabled queryset here to use a BentoAuthzScopedModelViewSet-derived viewset
    @async_to_sync
    async def get_queryset(self):
        return (
            m.Biosample.get_model_scoped_queryset(await get_request_discovery_scope(self.request))
            .prefetch_related(*BIOSAMPLE_PREFETCH)
            .select_related(*BIOSAMPLE_SELECT_REL)
            .order_by("id")
        )


@extend_schema(
    methods=["GET"],
    description="Return a list of all existing biosamples.",
)
@extend_schema(
    methods=["POST"],
    description="Return a list of biosamples based on a list of ids.",
)
class BiosampleBatchViewSet(BentoAuthzScopedModelGenericListViewSet):
    serializer_class = s.BiosampleSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = f.BiosampleFilter
    pagination_class = BatchResultsSetPagination
    renderer_classes = (
        *api_settings.DEFAULT_RENDERER_CLASSES,
        PhenopacketsRenderer,
        BiosamplesCSVRenderer,
        IndividualBentoSearchRenderer,
    )
    content_negotiation_class = FormatInPostContentNegotiation

    data_type = DATA_TYPE_PHENOPACKET

    @async_to_sync
    async def _get_filtered_queryset(self, ids_list: list[str] | None = None):
        # We pre-filter biosamples to the scope. This way, if they specify an ID outside the scope, it's just ignored
        #  - the requester won't even know if it exists.
        queryset = m.Biosample.get_model_scoped_queryset(await get_request_discovery_scope(self.request))

        if ids_list:
            queryset = queryset.filter(id__in=ids_list)

        return queryset.prefetch_related(*BIOSAMPLE_PREFETCH).select_related(*BIOSAMPLE_SELECT_REL).order_by("id")

    def get_queryset(self):
        return self._get_filtered_queryset(ids_list=self.request.data.get("id", None))

    def permission_from_request(self, request: DrfRequest):
        if self.action in ("list", "create", "export_fields"):
            # Here, "create" maps to the data query permission because we use create(..) (i.e., POST) as a way to run a
            # query with a large body.
            return P_QUERY_DATA
        return None  # viewset not implemented for any other action

    def list(self, request, *args, **kwargs):
        if (err := csv_fields_error_response(request, BiosamplesCSVRenderer)) is not None:
            return err
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        """
        Despite the name, this is a POST request for returning a list of biosamples. Since query parameters have a
        maximum size, POST requests can be used for large batches.
        """
        if (err := csv_fields_error_response(request, BiosamplesCSVRenderer)) is not None:
            return err

        queryset = self._get_filtered_queryset(ids_list=request.data.get("id", []))

        serializer = s.BiosampleSerializer(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        responses=inline_serializer(
            name="BiosampleExportField",
            fields={
                "key": serializers.CharField(),
                "label": serializers.CharField(),
            },
            many=True,
        ),
    )
    @action(detail=False, methods=["GET"], filter_backends=[], pagination_class=None)
    def export_fields(self, _request: DrfRequest, *_args, **_kwargs):
        """
        Return the available biosample export fields as key and label pairs.
        These are the columns available when exporting biosample data.
        """
        return Response(BiosamplesCSVRenderer.field_choices())


PHENOPACKET_PREFETCH = (
    *(f"biosamples__{p}" for p in BIOSAMPLE_PREFETCH),
    *(f"biosamples__{p}" for p in BIOSAMPLE_SELECT_REL),
    "meta_data__resources",
    "diseases",
    "phenotypic_features",
    "interpretations",
    "interpretations__diagnosis",
    "interpretations__diagnosis__genomic_interpretations",
    "interpretations__diagnosis__genomic_interpretations__biosample",
    "interpretations__diagnosis__genomic_interpretations__subject",
    "interpretations__diagnosis__genomic_interpretations__gene_descriptor",
    "interpretations__diagnosis__genomic_interpretations__variant_interpretation__variation_descriptor",
)

PHENOPACKET_SELECT_REL = (
    "dataset",
    "subject",
    "meta_data",
)


@extend_schema_view(
    list=extend_schema(description="List phenopackets."),
    create=extend_schema(description="Create a phenopacket."),
    retrieve=extend_schema(description="Retrieve a phenopacket by ID."),
    update=extend_schema(description="Replace a phenopacket by ID."),
    partial_update=extend_schema(description="Partially update a phenopacket by ID."),
    destroy=extend_schema(description="Delete a phenopacket by ID."),
)
class PhenopacketViewSet(PhenopacketsModelViewSet):
    serializer_class = s.PhenopacketSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = f.PhenopacketFilter
    lookup_value_regex = MODEL_ID_PATTERN

    # required to have discovery-scope-enabled queryset here to use a BentoAuthzScopedModelViewSet-derived viewset
    @async_to_sync
    async def get_queryset(self):
        return (
            m.Phenopacket.get_model_scoped_queryset(await get_request_discovery_scope(self.request))
            .prefetch_related(*PHENOPACKET_PREFETCH)
            .select_related(*PHENOPACKET_SELECT_REL)
            .annotate(project=F("dataset__project_id"))
            .order_by("id")
        )


@extend_schema(
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            response=OpenApiTypes.OBJECT,
            examples=[OpenApiExample("Phenopacket schema", value=PHENOPACKET_SCHEMA)],
        )
    },
)
@api_view(["GET"])
@permission_classes([BentoAllowAny])
def get_chord_phenopacket_schema(_request):
    """
    Chord phenopacket schema that can be shared with data providers.
    """
    # TODO: project-scope
    return Response(PHENOPACKET_SCHEMA)


@api_view(["GET"])
@permission_classes([BentoAllowAny])
def get_chord_phenopacket_subschema(_request, subschema: str):
    """
    Chord phenopacket subschema that can be shared with data providers.
    """
    # TODO: project-scope
    schema = phenopacket_resolver.lookup(ref=f"{phenopacket_base_uri}/{subschema}").contents
    return Response(schema)
