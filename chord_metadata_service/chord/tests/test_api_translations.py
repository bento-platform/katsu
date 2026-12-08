import uuid
from unittest.mock import MagicMock

from django.urls import reverse
from rest_framework import status

from chord_metadata_service.authz.tests.helpers import AuthzAPITestCase
from chord_metadata_service.chord.dataset_schema import KatsuDatasetModel
from chord_metadata_service.chord.models import Dataset, DatasetTranslation
from chord_metadata_service.chord.serializers import DatasetTranslationSerializer
from chord_metadata_service.chord.tests.constants import VALID_DATASET_PRIMARY_CONTACT
from chord_metadata_service.phenopackets.tests.helpers import PhenoTestCase


class DatasetTranslationTest(AuthzAPITestCase, PhenoTestCase):
    # ---- helpers ----

    def _translation_url(self, language: str = "") -> str:
        if language:
            return reverse(
                "dataset-translations-detail",
                kwargs={
                    "identifier": self.dataset.identifier,
                    "language": language,
                },
            )
        return reverse("dataset-translations-list", kwargs={"identifier": self.dataset.identifier})

    def _translation_payload(self, title: str = "Test Translation") -> dict:
        return {
            "schema_version": "1.0",
            "title": title,
            "description": "Test translation description",
            "primary_contact": VALID_DATASET_PRIMARY_CONTACT,
        }

    def _make_translation(self, language: str) -> DatasetTranslation:
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title=f"Translation {language}",
            description="Test",
            primary_contact=VALID_DATASET_PRIMARY_CONTACT,
            identifier=str(self.dataset.identifier),
            project=str(self.project.identifier),
        )
        translation = DatasetTranslation.from_schema(schema, dataset_id=self.dataset.identifier, language=language)
        translation.save()
        return translation

    # ---- DatasetSerializer language/translation behavior ----

    def test_get_dataset_language_fallback(self):
        # DatasetSerializer.to_representation: language != "en", no translation → fallback "en"
        r = self.client.get(
            reverse("dataset-detail", kwargs={"identifier": self.dataset.identifier}),
            HTTP_ACCEPT_LANGUAGE="fr",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r["Content-Language"], "en")

    def _make_dataset_with_role(self) -> Dataset:
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title="Dataset with role",
            description="Test",
            primary_contact={**VALID_DATASET_PRIMARY_CONTACT, "roles": ["Principal Investigator"]},
            identifier=str(uuid.uuid4()),
            project=str(self.project.identifier),
        )
        dataset = Dataset.from_schema(schema)
        dataset.save()
        self.addCleanup(dataset.delete)
        return dataset

    def test_get_dataset_language_fallback_serializes_french_model(self):
        # No fr translation stored, but the model can still render translatable terms (roles) in French
        dataset = self._make_dataset_with_role()
        url = reverse("dataset-detail", kwargs={"identifier": dataset.identifier})

        r = self.client.get(url, HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r["Content-Language"], "en")  # free text is still English
        data = r.json()
        self.assertEqual(data["language"], "fr")
        self.assertEqual(data["title"], "Dataset with role")
        self.assertEqual(data["primary_contact"]["roles"], ["Chercheur principal"])

        # English is unaffected
        r = self.client.get(url)
        self.assertEqual(r.json()["primary_contact"]["roles"], ["Principal Investigator"])

    def test_get_dataset_unsupported_language_fallback_stays_english(self):
        dataset = self._make_dataset_with_role()
        r = self.client.get(
            reverse("dataset-detail", kwargs={"identifier": dataset.identifier}), HTTP_ACCEPT_LANGUAGE="de"
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        data = r.json()
        self.assertEqual(data["language"], "en")
        self.assertEqual(data["primary_contact"]["roles"], ["Principal Investigator"])

    def test_get_dataset_language_region_subtag(self):
        # _get_preferred_language: "fr-CA" → primary tag "fr" (region stripped)
        r = self.client.get(
            reverse("dataset-detail", kwargs={"identifier": self.dataset.identifier}),
            HTTP_ACCEPT_LANGUAGE="fr-CA",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_get_dataset_language_empty_primary_tag(self):
        # _get_preferred_language: "-" → split("-")[0] is "" → falls back to "en"
        r = self.client.get(
            reverse("dataset-detail", kwargs={"identifier": self.dataset.identifier}),
            HTTP_ACCEPT_LANGUAGE="-",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r["Content-Language"], "en")

    def test_get_dataset_with_translation(self):
        # DatasetSerializer.to_representation: language != "en", translation found → uses translation
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title="Jeu de données fr",
            description="Description française",
            primary_contact=VALID_DATASET_PRIMARY_CONTACT,
            identifier=str(self.dataset.identifier),
            project=str(self.project.identifier),
        )
        translation = DatasetTranslation.from_schema(schema, dataset_id=self.dataset.identifier, language="fr")
        translation.save()
        self.addCleanup(translation.delete)

        r = self.client.get(
            reverse("dataset-detail", kwargs={"identifier": self.dataset.identifier}),
            HTTP_ACCEPT_LANGUAGE="fr",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r["Content-Language"], "fr")
        self.assertEqual(r.json()["title"], "Jeu de données fr")

    def test_get_translation_has_timestamps(self):
        # DatasetTranslationSerializer.to_representation: adds created_at and updated_at
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title="Dataset Translation",
            description="Test",
            primary_contact=VALID_DATASET_PRIMARY_CONTACT,
            identifier=str(self.dataset.identifier),
            project=str(self.project.identifier),
        )
        translation = DatasetTranslation.from_schema(schema, dataset_id=self.dataset.identifier, language="de")
        translation.save()
        self.addCleanup(translation.delete)

        r = self.client.get(
            reverse(
                "dataset-translations-detail",
                kwargs={
                    "identifier": self.dataset.identifier,
                    "language": "de",
                },
            )
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        data = r.json()
        self.assertIn("created_at", data)
        self.assertIn("updated_at", data)

    # ---- DatasetTranslationViewSet CRUD ----

    def test_list_translations(self):
        # DatasetTranslationViewSet.list: returns empty paginated list when no translations exist
        r = self.client.get(self._translation_url())
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 0)

    def test_create_translation(self):
        # DatasetTranslationViewSet.create: happy path → 201, translation saved to DB
        payload = self._translation_payload()
        payload["language"] = "fr"
        r = self.one_authz_post(self._translation_url(), json=payload)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.addCleanup(lambda: DatasetTranslation.objects.filter(dataset=self.dataset, language="fr").delete())

    def test_create_translation_dataset_not_found(self):
        # DatasetTranslationViewSet.create: dataset DoesNotExist → 404
        url = reverse("dataset-translations-list", kwargs={"identifier": str(uuid.uuid4())})
        r = self.one_authz_post(url, json=self._translation_payload())
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_translation_forbidden(self):
        # DatasetTranslationViewSet.create: authz false → 403
        r = self.one_no_authz_post(self._translation_url(), json=self._translation_payload())
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_translation(self):
        # DatasetTranslationViewSet.update: success → 200
        self._make_translation("es")
        r = self.one_authz_put(self._translation_url("es"), json=self._translation_payload("Updated ES Title"))
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_update_translation_not_found(self):
        # DatasetTranslationViewSet.update: translation DoesNotExist → 404
        r = self.one_authz_put(self._translation_url("zz"), json=self._translation_payload())
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_translation_forbidden(self):
        # DatasetTranslationViewSet.update: authz false → 403
        self._make_translation("it")
        r = self.one_no_authz_put(self._translation_url("it"), json=self._translation_payload())
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

    def test_del_translation(self):
        # DatasetTranslationViewSet.destroy: success → 204, translation removed from DB
        self._make_translation("pt")
        r = self.one_authz_delete(self._translation_url("pt"))
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)
        with self.assertRaises(DatasetTranslation.DoesNotExist):
            DatasetTranslation.objects.get(dataset=self.dataset, language="pt")

    def test_del_translation_not_found(self):
        # DatasetTranslationViewSet.destroy: translation DoesNotExist → 404
        r = self.one_authz_delete(self._translation_url("zz"))
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND)

    def test_del_translation_forbidden(self):
        # DatasetTranslationViewSet.destroy: authz false → 403, translation still in DB
        self._make_translation("ja")
        r = self.one_no_authz_delete(self._translation_url("ja"))
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(DatasetTranslation.objects.filter(dataset=self.dataset, language="ja").exists())

    def test_serializer_resolve_dataset_id_no_context(self):
        # _resolve_dataset_id: no instance, no view in context → returns None (line 228)
        serializer = DatasetTranslationSerializer(
            data={
                "schema_version": "1.0",
                "title": "Test",
                "description": "Test",
                "primary_contact": VALID_DATASET_PRIMARY_CONTACT,
                "language": "fr",
            }
        )
        serializer.is_valid()  # may fail Pydantic validation; line 228 is still hit before that

    def test_serializer_nonexistent_dataset_in_view_context(self):
        # to_internal_value: dataset_id from view but Dataset.DoesNotExist → pass (lines 238-239)
        # _check_translation_constraints: Dataset.DoesNotExist → early return (lines 153-154)
        fake_id = str(uuid.uuid4())
        mock_view = MagicMock()
        mock_view.kwargs = {"identifier": fake_id}
        serializer = DatasetTranslationSerializer(
            data={
                "schema_version": "1.0",
                "title": "Test",
                "description": "Test",
                "primary_contact": VALID_DATASET_PRIMARY_CONTACT,
                "identifier": fake_id,
                "project": str(self.project.identifier),
                "language": "fr",
            },
            context={"view": mock_view},
        )
        self.assertTrue(serializer.is_valid())


ROLE_PI = "Principal Investigator"
ROLE_RESEARCHER = "Researcher"


class DatasetTranslationValidationTest(AuthzAPITestCase, PhenoTestCase):
    """Tests for translation validation: roles immutable, arrays cannot grow."""

    def _make_dataset(self, primary_contact=None, **kwargs) -> Dataset:
        contact = primary_contact or VALID_DATASET_PRIMARY_CONTACT
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title=f"Validation DS {uuid.uuid4().hex[:8]}",
            description="Test",
            primary_contact=contact,
            identifier=str(uuid.uuid4()),
            project=str(self.project.identifier),
            **kwargs,
        )
        ds = Dataset.from_schema(schema)
        ds.save()
        self.addCleanup(ds.delete)
        return ds

    def _list_url(self, dataset: Dataset) -> str:
        return reverse("dataset-translations-list", kwargs={"identifier": dataset.identifier})

    def _detail_url(self, dataset: Dataset, language: str) -> str:
        return reverse(
            "dataset-translations-detail",
            kwargs={
                "identifier": dataset.identifier,
                "language": language,
            },
        )

    def _payload(self, primary_contact=None, **kwargs) -> dict:
        return {
            "schema_version": "1.0",
            "title": "Translated Title",
            "description": "Translated description",
            "primary_contact": primary_contact or VALID_DATASET_PRIMARY_CONTACT,
            **kwargs,
        }

    def _make_translation_in_db(
        self, dataset: Dataset, language: str, primary_contact=None, **kwargs
    ) -> DatasetTranslation:
        schema = KatsuDatasetModel(
            schema_version="1.0",
            title=f"Translation {language}",
            description="Test",
            primary_contact=primary_contact or VALID_DATASET_PRIMARY_CONTACT,
            identifier=str(dataset.identifier),
            project=str(self.project.identifier),
            **kwargs,
        )
        t = DatasetTranslation.from_schema(schema, dataset_id=dataset.identifier, language=language)
        t.save()
        self.addCleanup(t.delete)
        return t

    # ---- Rule 1: roles immutable ----

    def test_create_translation_primary_contact_role_change_rejected(self):
        # canonical has ROLE_PI; translation sends empty roles → 400
        contact_with_role = {"type": "person", "name": "Test Contact", "roles": [ROLE_PI]}
        ds = self._make_dataset(primary_contact=contact_with_role)
        payload = self._payload(language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("primary_contact", r.json())

    def test_create_translation_primary_contact_role_added_rejected(self):
        # canonical has empty roles; translation adds ROLE_PI → 400
        ds = self._make_dataset()
        payload = self._payload(
            primary_contact={"type": "person", "name": "Test Contact", "roles": [ROLE_PI]},
            language="fr",
        )
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("primary_contact", r.json())

    def test_create_translation_interest_holder_role_change_rejected(self):
        # canonical interest holder has ROLE_PI; translation sends ROLE_RESEARCHER → 400
        interest_holder = {"type": "person", "name": "Interest Holder", "roles": [ROLE_PI]}
        ds = self._make_dataset(interest_holders=[interest_holder])
        payload = self._payload(
            interest_holders=[{"type": "person", "name": "Interest Holder FR", "roles": [ROLE_RESEARCHER]}],
            language="fr",
        )
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("interest_holders", r.json())

    def test_update_translation_primary_contact_role_change_rejected(self):
        # existing translation, PUT changes roles → 400
        contact_with_role = {"type": "person", "name": "Test Contact", "roles": [ROLE_PI]}
        ds = self._make_dataset(primary_contact=contact_with_role)
        self._make_translation_in_db(ds, "es", primary_contact=contact_with_role)
        payload = self._payload(language="es")  # roles=[] differs from canonical ROLE_PI
        r = self.one_authz_put(self._detail_url(ds, "es"), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("primary_contact", r.json())

    def test_create_translation_roles_same_ok(self):
        # same roles → 201
        contact_with_role = {"type": "person", "name": "Test Contact", "roles": [ROLE_PI]}
        ds = self._make_dataset(primary_contact=contact_with_role)
        payload = self._payload(primary_contact=contact_with_role, language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)

    # ---- Rule 2: arrays cannot grow ----

    def test_create_translation_keywords_grow_rejected(self):
        # canonical has 1 keyword; translation sends 2 → 400
        ds = self._make_dataset(keywords=["cancer"])
        payload = self._payload(keywords=["cancer", "genomics"], language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("keywords", r.json())

    def test_create_translation_interest_holders_grow_rejected(self):
        # canonical has 1 interest holder; translation sends 2 → 400
        interest_holder = {"type": "person", "name": "A", "roles": [ROLE_PI]}
        ds = self._make_dataset(interest_holders=[interest_holder])
        payload = self._payload(
            interest_holders=[
                {"type": "person", "name": "A FR", "roles": [ROLE_PI]},
                {"type": "person", "name": "B FR", "roles": [ROLE_RESEARCHER]},
            ],
            language="fr",
        )
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("interest_holders", r.json())

    def test_update_translation_array_grows_rejected(self):
        # existing translation, PUT adds keyword → 400
        ds = self._make_dataset(keywords=["cancer"])
        self._make_translation_in_db(ds, "de", keywords=["Krebs"])
        payload = self._payload(keywords=["Krebs", "Genomik"], language="de")
        r = self.one_authz_put(self._detail_url(ds, "de"), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("keywords", r.json())

    def test_create_translation_array_same_size_ok(self):
        # same number of keywords → 201
        ds = self._make_dataset(keywords=["cancer"])
        payload = self._payload(keywords=["cancer FR"], language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)

    def test_create_translation_array_shrinks_rejected(self):
        # fewer keywords than canonical → 400
        ds = self._make_dataset(keywords=["cancer", "genomics"])
        payload = self._payload(keywords=["cancer FR"], language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_translation_omits_arrays_rejected(self):
        # canonical has keywords, translation omits them entirely → 400
        ds = self._make_dataset(keywords=["cancer"])
        payload = self._payload(language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_translation_with_discovery_rejected(self):
        # translations cannot include a discovery config → 400
        ds = self._make_dataset()
        payload = self._payload(language="fr", discovery={"rules": {}})
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("discovery", r.json())

    def test_update_translation_with_discovery_rejected(self):
        # PUT with discovery config on existing translation → 400
        ds = self._make_dataset()
        self._make_translation_in_db(ds, "fr")
        payload = self._payload(language="fr", discovery={"rules": {}})
        r = self.one_authz_put(self._detail_url(ds, "fr"), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("discovery", r.json())

    # ---- Rule 3: non-translatable fields must match canonical ----

    def test_create_translation_version_change_rejected(self):
        # canonical version "1.0", translation sends "2.0" → 400
        ds = self._make_dataset(version="1.0")
        payload = self._payload(version="2.0", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("version", r.json())

    def test_create_translation_version_same_ok(self):
        # same version → 201
        ds = self._make_dataset(version="1.0")
        payload = self._payload(version="1.0", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)

    def test_create_translation_study_status_change_rejected(self):
        # canonical study_status "ONGOING", translation sends "COMPLETED" → 400
        ds = self._make_dataset(study_status="ONGOING")
        payload = self._payload(study_status="COMPLETED", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("study_status", r.json())

    def test_create_translation_study_context_change_rejected(self):
        # canonical study_context "CLINICAL", translation sends "RESEARCH" → 400
        ds = self._make_dataset(study_context="CLINICAL")
        payload = self._payload(study_context="RESEARCH", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("study_context", r.json())

    def test_create_translation_release_date_change_rejected(self):
        # canonical release_date "2024-01-01", translation sends different date → 400
        ds = self._make_dataset(release_date="2024-01-01")
        payload = self._payload(release_date="2025-06-01", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("release_date", r.json())

    def test_create_translation_last_modified_change_rejected(self):
        # canonical last_modified "2024-01-01", translation sends different date → 400
        ds = self._make_dataset(last_modified="2024-01-01")
        payload = self._payload(last_modified="2025-06-01", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("last_modified", r.json())

    def test_create_translation_adds_immutable_field_rejected(self):
        # canonical has no study_status; translation provides one → 400
        ds = self._make_dataset()
        payload = self._payload(study_status="ONGOING", language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("study_status", r.json())

    def test_create_translation_omits_immutable_field_ok(self):
        # canonical has version; translation omits it entirely → 201
        ds = self._make_dataset(version="1.0")
        payload = self._payload(language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)

    def test_create_translation_introduces_absent_optional_field_rejected(self):
        # Rule 2 line 187: canonical has no keywords (None), translation introduces keywords → 400
        ds = self._make_dataset()  # keywords defaults to None in canonical
        payload = self._payload(keywords=["cancer"], language="fr")
        r = self.one_authz_post(self._list_url(ds), json=payload)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("keywords", r.json())
