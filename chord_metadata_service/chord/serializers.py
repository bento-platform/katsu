import uuid
from pydantic import ValidationError as PydValidationError
from bento_lib.discovery import DiscoveryConfig
from bento_lib.provenance.dataset import ProjectScopedDatasetModel, Role
from chord_metadata_service.chord.dataset_schema import KatsuDatasetModel
from chord_metadata_service.common.base_pydantic_jsonb import PydanticJSONBSerializer
from chord_metadata_service.resources.ingest import ingest_resource
from chord_metadata_service.discovery.scope import ValidatedDiscoveryScope
from chord_metadata_service.logger import logger
from chord_metadata_service.restapi.serializers import GenericSerializer
from django.db.models import Manager
from rest_framework import serializers

from .models import Project, ProjectJsonSchema, Dataset, DatasetTranslation
from .utils import get_censored_counts_for_serializer, prefetch_discovery_permissions_for_serializer

__all__ = [
    "ProjectSerializer",
    "ProjectJsonSchemaSerializer",
    "DatasetSerializer",
    "DatasetTranslationSerializer",
]


class DiscoveryConfigField(serializers.Field):
    """
    Custom field serializer/deserializer for the DiscoveryConfig Pydantic model, used as the value for discovery fields
    on the Project/Dataset models.
    """

    def to_representation(self, value):
        return value.model_dump(mode="json")

    def to_internal_value(self, data):
        try:
            return DiscoveryConfig.model_validate(data)
        except PydValidationError as e:
            raise serializers.ValidationError(detail=str(e))


#############################################################
#                                                           #
#              Project Management  Serializers              #
#                                                           #
#############################################################


def _dataset_scope(dataset: Dataset) -> ValidatedDiscoveryScope:
    return ValidatedDiscoveryScope(dataset.project, dataset)


class DatasetListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        datasets = data.all() if isinstance(data, Manager) else data
        # Resolve discovery permissions for every dataset in one authz request, instead of one per dataset
        prefetch_discovery_permissions_for_serializer(self.context, [_dataset_scope(d) for d in datasets], logger)
        return super().to_representation(datasets)


class DatasetSerializer(PydanticJSONBSerializer):
    schema_class = KatsuDatasetModel

    counts_by_entity = serializers.SerializerMethodField()

    class Meta:
        model = Dataset
        exclude = ["additional_resources"]
        read_only_fields = ["created_at", "updated_at"]
        list_serializer_class = DatasetListSerializer

    def to_internal_value(self, data):
        if "stakeholders" in data:
            # Legacy name for interest_holders. bento_lib accepts it as an alias, but a partial update merges the
            # request over the existing payload, where interest_holders is always present and would take precedence.
            data = {**data}
            data.setdefault("interest_holders", data.pop("stakeholders"))
        if self.instance:
            data = {**data, "identifier": str(self.instance.identifier)}
        elif not data.get("identifier"):
            data = {**data, "identifier": str(uuid.uuid4())}
        return super().to_internal_value(data)

    def to_representation(self, instance):
        language = self.context.get("language", "en")

        if language != "en":
            prefetched = getattr(instance, "prefetched_translations", None)
            if prefetched is not None:
                translation = prefetched[0] if prefetched else None
            else:
                try:
                    translation = DatasetTranslation.objects.get(dataset_id=instance.identifier, language=language)
                except DatasetTranslation.DoesNotExist:
                    translation = None

            if translation is not None:
                data = translation.to_schema().model_dump(mode="json")
                self.context["_content_language"] = language
            elif language in Role.available_languages():
                # No stored translation, but the model itself can still render translatable terms (roles, etc.) in
                # this language - serialize the canonical payload with the language set. Free text (title, description,
                # etc.) is still the canonical English, so Content-Language stays "en".
                data = instance.to_schema().model_copy(update={"language": language}).model_dump(mode="json")
                self.context.setdefault("_content_language", "en")
            else:
                data = super().to_representation(instance)
                self.context.setdefault("_content_language", "en")
        else:
            data = super().to_representation(instance)
            self.context.setdefault("_content_language", "en")

        data["created_at"] = instance.created_at
        data["updated_at"] = instance.updated_at
        data["counts_by_entity"] = self.get_counts_by_entity(instance)
        data["translations"] = [t.language for t in instance.translations.all()]
        return data

    def get_counts_by_entity(self, obj):
        request = self.context.get("request")
        if not request or request.method not in ("GET", "HEAD", "OPTIONS"):
            return {}
        return get_censored_counts_for_serializer(request, _dataset_scope(obj), logger, context=self.context)

    def _sync_schema_resources(self, instance: Dataset) -> None:
        schema: KatsuDatasetModel = self._validated_schema
        if not schema.resources:
            return
        for vr in schema.resources:
            r = ingest_resource(
                {
                    "namespace_prefix": vr.namespace_prefix,
                    "version": vr.version,
                    "name": vr.name,
                    "url": str(vr.url),
                    "iri_prefix": str(vr.iri_prefix),
                },
                logger,
            )
            instance.additional_resources.add(r)

    def create(self, validated_data):
        instance = super().create(validated_data)
        self._sync_schema_resources(instance)
        return instance

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        self._sync_schema_resources(instance)
        return instance


def _roles_for(contact) -> list:
    """Return roles list for a contact, defaulting to empty list."""
    return getattr(contact, "roles", []) or []


# 'discovery' is also explicitly blocked in DatasetTranslationSerializer.to_internal_value,
# but must be immutable here too so Rule 2 doesn't fire when it's omitted.
_IMMUTABLE_FIELDS = frozenset(
    {"version", "release_date", "last_modified", "study_status", "study_context", "discovery", "pcgl_dac_id"}
)


def _check_translation_constraints(translation: ProjectScopedDatasetModel):
    """
    Validate three invariants that translations must respect vs. the canonical (English) dataset:
      1. roles on primary_contact and each interest holder cannot change.
      2. no field present in canonical may be removed (set to None) in a translation, and
         no field absent in canonical may be introduced; for list fields, lengths must also match exactly.
      3. non-translatable fields (version, release_date, last_modified, study_status,
         study_context, discovery, dac_id) must equal the canonical value exactly if
         provided; omitting them is allowed.
    """
    try:
        dataset = Dataset.objects.get(identifier=str(translation.identifier))
    except Dataset.DoesNotExist:
        return

    canonical = dataset.to_schema()
    errors = {}

    # Rule 1: roles immutable
    c_roles = _roles_for(canonical.primary_contact)
    t_roles = _roles_for(translation.primary_contact)
    if c_roles != t_roles:
        errors["primary_contact"] = ["Roles cannot change in a translation."]

    c_interest_holders = canonical.interest_holders or []
    t_interest_holders = translation.interest_holders or []
    for i, (c_ih, t_ih) in enumerate(zip(c_interest_holders, t_interest_holders)):
        if _roles_for(c_ih) != _roles_for(t_ih):
            errors.setdefault("interest_holders", []).append(
                f"Interest holder at index {i}: roles cannot change in a translation."
            )

    # Rule 2: translations cannot remove or add data to any shared field
    # (immutable fields are exempt — omitting them is always allowed)
    shared_fields = canonical.model_fields.keys() & translation.model_fields.keys()
    for field in shared_fields:
        if field in _IMMUTABLE_FIELDS:
            continue

        c_val = getattr(canonical, field, None)
        t_val = getattr(translation, field, None)

        c_empty = c_val is None or (isinstance(c_val, list) and len(c_val) == 0)
        t_empty = t_val is None or (isinstance(t_val, list) and len(t_val) == 0)
        if c_empty:
            if not t_empty:
                errors[field] = [f"Translation cannot introduce '{field}' (not present in canonical)."]
            continue

        if t_val is None:
            errors[field] = [f"Translation cannot remove '{field}' (present in canonical)."]
        elif isinstance(c_val, list):
            t_len = len(t_val) if isinstance(t_val, list) else 0
            if t_len != len(c_val):
                errors[field] = [
                    f"Translation must have the same number of items in '{field}' as canonical "
                    f"(canonical has {len(c_val)}, translation has {t_len})."
                ]

    # Rule 3: if an immutable field is present in the translation it must match canonical exactly
    for field in _IMMUTABLE_FIELDS:
        c_val = getattr(canonical, field, None)
        t_val = getattr(translation, field, None)
        if t_val is not None and t_val != c_val:
            errors[field] = [f"'{field}' cannot change in a translation (expected {c_val!r}, got {t_val!r})."]

    if errors:
        raise serializers.ValidationError(errors)


class DatasetTranslationSerializer(PydanticJSONBSerializer):
    schema_class = ProjectScopedDatasetModel

    class Meta:
        model = DatasetTranslation
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at", "dataset"]

    def _resolve_dataset_id(self) -> str | None:
        if self.instance is not None:
            return str(self.instance.dataset_id)
        view = self.context.get("view")
        if view is not None:
            return view.kwargs.get("identifier")
        return None

    def to_internal_value(self, data):
        if "discovery" in data:
            raise serializers.ValidationError({"discovery": ["Translations cannot include a discovery configuration."]})
        dataset_id = self._resolve_dataset_id()
        if dataset_id is not None:
            try:
                dataset = Dataset.objects.get(identifier=dataset_id)
                data = {**data, "identifier": dataset_id, "project": str(dataset.project_id)}
            except Dataset.DoesNotExist:
                pass  # view handles 404
        result = super().to_internal_value(data)
        _check_translation_constraints(self._validated_schema)
        return result

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["created_at"] = instance.created_at
        data["updated_at"] = instance.updated_at
        return data


class ProjectJsonSchemaSerializer(GenericSerializer):
    id = serializers.CharField(read_only=True)

    class Meta:
        model = ProjectJsonSchema
        fields = "__all__"


def _project_scopes(project: Project) -> list[ValidatedDiscoveryScope]:
    return [ValidatedDiscoveryScope(project, None), *(_dataset_scope(d) for d in project.datasets.all())]


class ProjectListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        projects = data.all() if isinstance(data, Manager) else data
        # Resolve discovery permissions for every project and dataset in one authz request, instead of one per object
        prefetch_discovery_permissions_for_serializer(
            self.context, [s for p in projects for s in _project_scopes(p)], logger
        )
        return super().to_representation(projects)


class ProjectSerializer(serializers.ModelSerializer):
    # Don't inherit GenericSerializer to not pop empty fields

    always_include = (
        "title",
        "description",
        "discovery",
        "counts",
    )

    discovery = DiscoveryConfigField(required=False, allow_null=True)
    datasets = DatasetSerializer(read_only=True, many=True)
    project_schemas = ProjectJsonSchemaSerializer(read_only=True, many=True)

    counts = serializers.SerializerMethodField()

    # noinspection PyMethodMayBeStatic
    def validate_title(self, value):
        if len(value.strip()) < 3:
            raise serializers.ValidationError("Name must be at least 3 characters")
        return value.strip()

    def to_representation(self, instance):
        # No-op when already prefetched by ProjectListSerializer; otherwise (e.g., retrieve) batches this project and
        # its datasets into a single authz request.
        prefetch_discovery_permissions_for_serializer(self.context, _project_scopes(instance), logger)
        return super().to_representation(instance)

    def get_counts(self, obj):
        request = self.context.get("request")
        scope = ValidatedDiscoveryScope(obj, None)
        return get_censored_counts_for_serializer(request, scope, logger, context=self.context)

    class Meta:
        model = Project
        fields = "__all__"
        list_serializer_class = ProjectListSerializer
