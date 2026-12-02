from importlib import import_module

from django.apps import apps

from chord_metadata_service.chord.models import Dataset
from chord_metadata_service.chord.tests.constants import VALID_DATASET_PRIMARY_CONTACT
from chord_metadata_service.phenopackets.tests.helpers import PhenoTestCase

migration = import_module("chord_metadata_service.chord.migrations.0016_rename_stakeholders_to_interest_holders")


class InterestHoldersMigrationTest(PhenoTestCase):
    def _set_data(self, **kwargs):
        # Bypass schema validation to store a payload in the pre-migration shape
        data = {"schema_version": "1.0", "description": "Test", "primary_contact": VALID_DATASET_PRIMARY_CONTACT}
        Dataset.objects.filter(pk=self.dataset.pk).update(data={**data, **kwargs})

    def _migrate(self):
        migration.rename_stakeholders(apps, None)
        self.dataset.refresh_from_db()

    def test_renames_key_and_roles(self):
        person = {"type": "person", "name": "A", "roles": ["Stakeholder", "Partner"]}
        self._set_data(primary_contact=person, stakeholders=[person])
        self._migrate()

        self.assertNotIn("stakeholders", self.dataset.data)
        self.assertEqual(self.dataset.data["interest_holders"][0]["roles"], ["Interest Holder", "Partner"])
        self.assertEqual(self.dataset.data["primary_contact"]["roles"], ["Interest Holder", "Partner"])
        self.assertEqual(self.dataset.to_schema().interest_holders[0].name, "A")

    def test_renames_french_role(self):
        person = {"type": "person", "name": "A", "roles": ["Partie prenante"]}
        self._set_data(language="fr", stakeholders=[person])
        self._migrate()

        self.assertEqual(self.dataset.data["interest_holders"][0]["roles"], ["Détenteur d'intérêts"])
        self.assertEqual(self.dataset.to_schema().interest_holders[0].roles, ["Interest Holder"])

    def test_leaves_other_payloads_unchanged(self):
        self._set_data(keywords=["Stakeholder"])
        self._migrate()

        self.assertEqual(self.dataset.data["keywords"], ["Stakeholder"])
        self.assertNotIn("interest_holders", self.dataset.data)
