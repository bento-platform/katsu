import csv
import io
import json
from copy import deepcopy
import uuid

import openpyxl
from aioresponses import aioresponses
from bento_lib.discovery import DiscoveryConfig, RULES_NO_PERMISSIONS
from datetime import datetime
from django.conf import settings
from django.urls import reverse
from django.test import TestCase, override_settings
from rest_framework import status
from typing import Literal, TypedDict

from chord_metadata_service.authz.tests.helpers import DTAccessLevel, AuthzAPITestCase
from chord_metadata_service.chord import models as ch_m
from chord_metadata_service.chord.dataset_schema import KatsuDatasetModel
from chord_metadata_service.chord.tests import constants as ch_c
from chord_metadata_service.chord.tests.helpers import create_dataset
from chord_metadata_service.discovery import responses as dres
from chord_metadata_service.discovery.schemas import DISCOVERY_SCHEMA
from chord_metadata_service.patients import models as pa_m
from chord_metadata_service.phenopackets import models as ph_m
from chord_metadata_service.phenopackets.tests import constants as ph_c
from chord_metadata_service.restapi.api_renderers import XLSX_MEDIA_TYPE
from chord_metadata_service.experiments import models as exp_m
from chord_metadata_service.experiments.tests import constants as exp_c

from chord_metadata_service.restapi.pagination import DEFAULT_PAGE_SIZE
from chord_metadata_service.restapi.tests.constants import (
    VALID_INDIVIDUALS,
    INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_LIST,
    INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT,
)
from .constants import (
    CONFIG_PUBLIC_TEST_SEARCH_SEX_ONLY,
    DISCOVERY_CONFIG_TEST,
    DISCOVERY_CONFIG_TEST_ROUNDING,
    CONFIG_PUBLIC_TEST_SEARCH_UNSET_FIELDS,
    DISCOVERY_CONFIG_EXTRA_PROPERTIES,
)


def _iso(ts: datetime) -> str:
    return ts.isoformat().replace("+00:00", "Z")


class ScopedDiscoveryTestCase(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        # fallback on the node's discovery config
        cls.project_a = ch_m.Project.objects.create(
            title="Test project A",
            description="test description",
            discovery=None,
        )
        cls.id_proj_a = cls.project_a.identifier
        # use provided dataset discovery config
        schema_a = KatsuDatasetModel(
            schema_version="1.0",
            title="Dataset 1",
            description="Test dataset",
            primary_contact=ch_c.VALID_DATASET_PRIMARY_CONTACT,
            project=str(cls.project_a.identifier),
            identifier=str(uuid.uuid4()),
        )
        cls.dataset_a = ch_m.Dataset.from_schema(schema_a)
        cls.dataset_a.discovery = DISCOVERY_CONFIG_EXTRA_PROPERTIES
        cls.dataset_a.save()
        cls.dataset_a.refresh_from_db()
        cls.id_ds_a = cls.dataset_a.identifier

        # use provided project discovery config
        cls.project_b = ch_m.Project.objects.create(
            title="Test project B",
            description="test description",
            discovery=CONFIG_PUBLIC_TEST_SEARCH_SEX_ONLY,
        )
        cls.id_proj_b = cls.project_b.identifier
        # Should fallback on project's discovery config
        schema_b = KatsuDatasetModel(
            schema_version="1.0",
            title="Dataset 2",
            description="Test dataset 2",
            primary_contact=ch_c.VALID_DATASET_PRIMARY_CONTACT,
            project=str(cls.project_b.identifier),
            identifier=str(uuid.uuid4()),
        )
        cls.dataset_b = ch_m.Dataset.from_schema(schema_b)
        cls.dataset_b.save()
        cls.dataset_b.refresh_from_db()
        cls.id_ds_b = cls.dataset_b.identifier


TestDiscoveryConfigKey = Literal["public", "sex_only", "extra_props", "none"]


class TestDiscoveryConfigsDict(TypedDict):
    public: DiscoveryConfig
    sex_only: DiscoveryConfig
    extra_props: DiscoveryConfig
    none: None


class DiscoverySearchFieldsTest(AuthzAPITestCase, ScopedDiscoveryTestCase):
    def setUp(self) -> None:
        # create 2 phenopackets for 2 individuals; each individual has 1 biosample;
        # one of phenopackets has 1 phenotypic feature and 1 disease
        self.individual_1 = pa_m.Individual.objects.create(**ph_c.VALID_INDIVIDUAL_1)
        self.metadata_1 = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
        self.phenopacket_1 = ph_m.Phenopacket.objects.create(
            **ph_c.valid_phenopacket(subject=self.individual_1, meta_data=self.metadata_1), dataset=self.dataset_a
        )
        self.disease = ph_m.Disease.objects.create(**ph_c.VALID_DISEASE_1)
        self.biosample_1 = ph_m.Biosample.objects.create(**ph_c.valid_biosample_1(self.individual_1))
        self.phenotypic_feature = ph_m.PhenotypicFeature.objects.create(
            **ph_c.valid_phenotypic_feature(self.biosample_1, self.phenopacket_1)
        )
        self.phenopacket_1.biosamples.set([self.biosample_1])
        self.phenopacket_1.diseases.set([self.disease])

        # experiments
        self.instrument = exp_m.Instrument.objects.create(**exp_c.valid_instrument())
        self.experiment = exp_m.Experiment.objects.create(
            **exp_c.valid_experiment(self.biosample_1, self.instrument, dataset=self.dataset_a)
        )
        self.experiment_result = exp_m.ExperimentResult.objects.create(**exp_c.valid_experiment_result())
        self.experiment.experiment_results.set([self.experiment_result])

    def assert_response_section_fields(self, response_obj: dict, config: dict):
        self.assertSetEqual(
            set(field["id"] for section in response_obj["sections"] for field in section["fields"]),
            set(field for section in config["search"] for field in section["fields"]),
        )

    @staticmethod
    def discovery_test_configs() -> TestDiscoveryConfigsDict:
        return {
            "public": settings.CONFIG_PUBLIC,
            "sex_only": CONFIG_PUBLIC_TEST_SEARCH_SEX_ONLY,
            "extra_props": DISCOVERY_CONFIG_EXTRA_PROPERTIES,
            "none": None,
        }

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_search_fields_configured(self):
        search_fields_url = reverse("discovery-search-fields")

        subtest_params: list[tuple[DTAccessLevel, str, int, TestDiscoveryConfigKey | dict]] = [
            # SCOPE: whole node
            ("counts", "", status.HTTP_200_OK, "public"),
            # SCOPE: project_a (same discovery as whole node)
            ("counts", f"?project={str(self.id_proj_a)}", status.HTTP_200_OK, "public"),
            # SCOPE: project_b (discovery search sex only)
            ("counts", f"?project={str(self.id_proj_b)}", status.HTTP_200_OK, "sex_only"),
            # SCOPE: dataset_a (discovery with dataset specific extra_properties)
            ("counts", f"?dataset={str(self.id_ds_a)}", status.HTTP_200_OK, "extra_props"),
            # SCOPE: non-existant dataset
            ("counts", f"?dataset={uuid.uuid4()}", status.HTTP_404_NOT_FOUND, "none"),
            # SCOPE: non-existant project
            ("counts", f"?project={uuid.uuid4()}", status.HTTP_404_NOT_FOUND, "none"),
            # SCOPE: dataset_b
            #  - fallback on project's config, responses should be the same
            #  - see above - CONFIG_PUBLIC_TEST_SEARCH_SEX_ONLY
            ("counts", f"?dataset={self.id_ds_b}", status.HTTP_200_OK, "sex_only"),
            # SCOPE: project_a + dataset_b (invalid)
            ("counts", f"?project={str(self.id_proj_a)}&dataset={self.id_ds_b}", status.HTTP_404_NOT_FOUND, "none"),
            # SCOPE: project_a + dataset_a (valid)
            #  - same as dataset_a - DISCOVERY_CONFIG_EXTRA_PROPERTIES
            ("counts", f"?project={str(self.id_proj_a)}&dataset={self.id_ds_a}", status.HTTP_200_OK, "extra_props"),
            # invalid UUID for project
            ("counts", "?project=not-a-uuid", status.HTTP_404_NOT_FOUND, "none"),
            # invalid UUID for dataset
            ("counts", "?dataset=not-a-uuid", status.HTTP_404_NOT_FOUND, "none"),
            # ------------------------------------------ lacking permissions ------------------------------------------
            #  - no sections with permissions -> a response with no sections available
            ("none", "", status.HTTP_200_OK, {"sections": []}),
            ("bool", f"?project={str(self.id_proj_a)}", status.HTTP_200_OK, {"sections": []}),
        ]

        # use key aliases for configs to make subtest failure output more readable
        dtc = self.discovery_test_configs()  # to get injected CONFIG_PUBLIC, need to calculate this in-test

        for params in subtest_params:
            with self.subTest(params=params):
                level, qp, expected_status_code, config_key_or_res = params
                res = self.dt_get(level, f"{search_fields_url}{qp}")
                self.assertEqual(res.status_code, expected_status_code)

                if isinstance(config_key_or_res, dict):
                    self.assertDictEqual(res.json(), config_key_or_res)
                else:
                    expected_body_config: DiscoveryConfig | None = dtc[config_key_or_res]
                    if expected_body_config is not None:
                        self.assert_response_section_fields(res.json(), expected_body_config.model_dump(mode="json"))

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_discovery_search_fields_not_configured(self):
        response = self.dt_authz_counts_get(reverse("discovery-search-fields"), content_type="application/json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response_obj = response.json()
        self.assertIsInstance(response_obj, dict)
        self.assertEqual(response_obj, dres.NO_PUBLIC_FIELDS_CONFIGURED)

    @override_settings(CONFIG_PUBLIC=CONFIG_PUBLIC_TEST_SEARCH_UNSET_FIELDS)
    def test_discovery_search_fields_missing_extra_properties(self):
        response = self.dt_authz_counts_get(reverse("discovery-search-fields"), content_type="application/json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_response_section_fields(response.json(), settings.CONFIG_PUBLIC.model_dump(mode="json"))


class DiscoveryOverviewTest(AuthzAPITestCase, ScopedDiscoveryTestCase):
    def setUp(self) -> None:
        self.url = "/api/discovery"

        # individuals (count 8)
        individuals = {
            f"individual_{i}": pa_m.Individual.objects.create(**ind) for i, ind in enumerate(VALID_INDIVIDUALS, start=1)
        }
        # all individuals are in phenopackets that belong to dataset_a
        phenopackets = {
            f"phenopacket_{ind_label}": ph_m.Phenopacket.objects.create(
                **ph_c.valid_phenopacket(
                    subject=ind,
                    meta_data=ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1),
                    id=f"phenopacket_{ind_label}",
                ),
                dataset=self.dataset_a,
            )
            for ind_label, ind in individuals.items()
        }
        # biosamples
        self.biosample_1 = ph_m.Biosample.objects.create(**ph_c.valid_biosample_1(individuals["individual_1"]))
        self.biosample_2 = ph_m.Biosample.objects.create(**ph_c.valid_biosample_2(individuals["individual_2"]))
        phenopackets["phenopacket_individual_1"].biosamples.set([self.biosample_1])
        phenopackets["phenopacket_individual_2"].biosamples.set([self.biosample_2])
        # experiments
        self.instrument = exp_m.Instrument.objects.create(**exp_c.valid_instrument())
        self.experiment = exp_m.Experiment.objects.create(
            **exp_c.valid_experiment(self.biosample_1, self.instrument, dataset=self.dataset_a)
        )
        self.experiment_result = exp_m.ExperimentResult.objects.create(**exp_c.valid_experiment_result())
        self.experiment.experiment_results.set([self.experiment_result])
        # make a copy and create experiment 2
        experiment_2 = deepcopy(exp_c.valid_experiment(self.biosample_2, self.instrument, dataset=self.dataset_a))
        experiment_2["id"] = "experiment:2"
        self.experiment = exp_m.Experiment.objects.create(**experiment_2)

        self.data_type_counts_ds_a: dict[str, int] = {
            "individual": pa_m.Individual.objects.all().count(),
            "biosample": ph_m.Biosample.objects.all().count(),
            "experiment": exp_m.Experiment.objects.all().count(),  # two - below censor threshold for counts-access
        }

        self.data_type_counts_ds_b: dict[str, int] = {
            "individual": 0,
            "biosample": 0,
            "experiment": 0,
        }

    def assert_counts_censored(self, overview_response: dict, discovery: DiscoveryConfig, dts: dict[str, int]):
        count_threshold = discovery.rules.count_threshold
        for data_type in dts.keys():
            response_count = overview_response["counts"][data_type]
            if dts[data_type] <= count_threshold:
                self.assertEqual(response_count, 0)
            else:
                self.assertEqual(response_count, dts[data_type])

    def assert_bools_censored(self, overview_response: dict, discovery: DiscoveryConfig, dts: dict[str, int]):
        count_threshold = discovery.rules.count_threshold
        for data_type in dts.keys():
            response_val = overview_response["counts"][data_type]
            # sub-threshold --> false response, above-threshold --> true response
            self.assertEqual(response_val, dts[data_type] > count_threshold)

    def assert_counts_not_censored(self, overview_response: dict, dts: dict[str, int]):
        for data_type in dts.keys():
            response_count = overview_response["counts"][data_type]
            self.assertEqual(response_count, dts[data_type])

    def assert_scoped_fields(
        self, overview_response: dict, discovery: DiscoveryConfig, expected_fields: set[str] | None = None
    ):
        response_fields = set(field for field in overview_response["fields"].keys())
        chart_fields = set(discovery.get_chart_field_ids()) if expected_fields is None else expected_fields
        self.assertSetEqual(response_fields, chart_fields)

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_empty_discovery(self):
        res = self.dt_authz_full_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
        self.assertDictEqual(res.json(), {"message": "No public data available."})

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_overview(self):
        node_discovery = settings.CONFIG_PUBLIC

        subtest_params: list[tuple[str, int, DiscoveryConfig | None, dict[str, int] | None]] = [
            # --- VALID ---
            # SCOPE: whole node
            ("", status.HTTP_200_OK, node_discovery, self.data_type_counts_ds_a),  # everything is in dataset a
            # SCOPE: project_a (whole node fallback)
            (f"?project={self.id_proj_a}", status.HTTP_200_OK, node_discovery, self.data_type_counts_ds_a),
            # SCOPE: dataset_a
            (
                f"?dataset={self.id_ds_a}",
                status.HTTP_200_OK,
                self.dataset_a.discovery,
                self.data_type_counts_ds_a,
            ),
            # SCOPE: project_b
            (
                f"?project={self.id_proj_b}",
                status.HTTP_200_OK,
                self.project_b.discovery,
                self.data_type_counts_ds_b,
            ),
            # SCOPE: dataset_b (project_b fallback)
            (
                f"?dataset={self.id_ds_b}",
                status.HTTP_200_OK,
                self.project_b.discovery,
                self.data_type_counts_ds_b,
            ),
            # --- INVALID ---
            # invalid UUID for project (not found; IDs are not of this format)
            ("?project=not-a-uuid", status.HTTP_404_NOT_FOUND, None, None),
            # dataset ID with a valid format which does not exist (invalid formats: see
            # test_overview_invalid_dataset_id_not_echoed)
            ("?dataset=not-a-uuid", status.HTTP_404_NOT_FOUND, None, None),
        ]

        for i, params in enumerate(subtest_params):
            with self.subTest(params=(i, *params)):
                qp, expected_status_code, discovery, dts = params
                url = f"{self.url}{qp}"

                if discovery:
                    # none and bool-level permissions should get forbidden errors for overview, currently
                    res = self.dt_get("none", url)
                    self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

                # with bool permissions, we should get the expected status code + (if success) True/False
                #  based on censored count
                res = self.dt_get("bool", url)
                self.assertEqual(res.status_code, expected_status_code)

                if discovery:
                    res_json = res.json()
                    self.assertIsInstance(res_json, dict)
                    self.assert_bools_censored(res_json, discovery, dts)
                    # scoped fields but without any data right now for bools:
                    #   no fields have counts permissions, so we don't get any fields back
                    self.assert_scoped_fields(res_json, discovery, expected_fields=set())

                # with counts permissions, we should get the expected status code + (if success) censored counts, but we
                # may be missing some fields

                res = self.dt_get("counts", url)
                self.assertEqual(res.status_code, expected_status_code)

                if discovery:
                    res_json = res.json()
                    self.assertIsInstance(res_json, dict)
                    self.assert_counts_censored(res_json, discovery, dts)

                    expected_fields = set(discovery.get_chart_field_ids())

                    if not res_json["counts"].get("phenopacket"):
                        expected_fields -= {"measurement_tumor_length"}
                    if not res_json["counts"].get("individual"):
                        expected_fields -= {"age", "sex"}
                    if not res_json["counts"].get("biosample"):
                        # remove biosample fields from expected response if biosamples censored
                        expected_fields -= {"tissues", "diagnostic_markers"}

                    self.assert_scoped_fields(res_json, discovery, expected_fields=expected_fields)

                # with full permissions, we should get the expected status code + (if success) uncensored counts plus
                # all scoped field responses

                res = self.dt_get("full", url)
                self.assertEqual(res.status_code, expected_status_code)

                if discovery:
                    res_json = res.json()
                    self.assertIsInstance(res_json, dict)
                    self.assert_counts_not_censored(res_json, dts)
                    self.assert_scoped_fields(res_json, discovery)  # should have all fields, even ones with 0-counts

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_overview_external_dataset_id(self):
        # Datasets from PCGL use the PCGL study ID (not a UUID) as their identifier
        study_id = "STUDY0002"
        create_dataset(self.id_proj_a, study_id, title="PCGL study")

        # No data, so discovery is empty
        empty_counts = {"phenopacket": 0, "individual": 0, "biosample": 0, "experiment": 0, "experiment_result": 0}
        for qp in (f"?dataset={study_id}", f"?project={self.id_proj_a}&dataset={study_id}"):
            with self.subTest(qp=qp):
                res = self.dt_authz_counts_get(f"{self.url}{qp}")
                self.assertEqual(res.status_code, status.HTTP_200_OK)
                self.assertDictEqual(res.json()["counts"], empty_counts)

    def test_overview_invalid_dataset_id_not_echoed(self):
        for bad_id in ("<script>", "a\nb", "x" * 129):
            with self.subTest(bad_id=bad_id):
                res = self.dt_authz_counts_get(self.url, {"dataset": bad_id})
                self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
                self.assertNotIn(bad_id, res.content.decode("utf-8"))

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_overview_project_dataset(self):
        # SCOPE: project_a + dataset_a
        response = self.dt_authz_counts_get(f"{self.url}?project={self.id_proj_a}&dataset={self.id_ds_a}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        res_json = response.json()
        discovery = self.dataset_a.discovery
        # we only have two biosamples, so any fields involving them (tissues, diagnostic_markers) or experiments
        # (theoretically) gets censored.
        self.assert_scoped_fields(
            res_json,
            discovery,
            expected_fields=set(discovery.get_chart_field_ids()) - {"tissues", "diagnostic_markers"},
        )
        # because we only have two biosamples, counts of biosamples + entities nested under (experiments)
        self.assertDictEqual(
            res_json["counts"],
            {
                "phenopacket": 8,
                "individual": 8,
                "biosample": 0,
                "experiment": 0,
                "experiment_result": 0,
            },
        )

        # SCOPE: project_a + dataset_b (invalid)
        response_invalid = self.dt_authz_counts_get(f"{self.url}?project={self.id_proj_a}&dataset={self.id_ds_b}")
        self.assertEqual(response_invalid.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_EXTRA_PROPERTIES)
    def test_overview_bins(self):
        # test that there is the correct number of data entries for number
        # histograms, vs. number of bins
        response = self.dt_authz_counts_get(self.url)
        response_obj = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response_obj, dict)
        self.assertEqual(
            # 1 more bin than intervals expected: e.g. for config.bins = [2, 3, 4],
            # we expect data entries for ≤2, [2 3), [3 4), ≥4
            len(response_obj["fields"]["lab_test_result_value"]["definition"]["config"]["bins"]) + 1,
            len(response_obj["fields"]["lab_test_result_value"]["data"]),
        )

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_overview_no_config(self):
        response = self.dt_authz_counts_get(self.url)
        response_obj = response.json()
        self.assertIsInstance(response_obj, dict)
        self.assertEqual(response_obj, dres.NO_PUBLIC_DATA_AVAILABLE)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_counts_by_dataset_ds_level_permissions(self):
        # Both project-level and dataset-level counts permissions: counts_by_dataset should be exposed.
        with aioresponses() as m:
            self.mock_authz_eval_result(m, self.dt_counts_eval_res)  # project-level counts
            self.mock_authz_eval_result(m, self.dt_counts_eval_res)  # dataset-level counts
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        res_json = response.json()
        counts_by_dataset = res_json["counts_by_dataset"]
        # all data lives in dataset_a, so it should appear in the breakdown
        self.assertIn(str(self.id_ds_a), counts_by_dataset)
        ds_counts = counts_by_dataset[str(self.id_ds_a)]
        # 8 phenopackets and individuals are above the threshold (5), biosamples/experiments are not
        self.assertEqual(ds_counts["phenopacket"], 8)
        self.assertEqual(ds_counts["individual"], 8)
        self.assertEqual(ds_counts["biosample"], 0)
        self.assertEqual(ds_counts["experiment"], 0)
        # top-level counts should match the per-dataset aggregation
        self.assertDictEqual(res_json["counts"], ds_counts)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_counts_by_dataset_proj_level_only(self):
        # Project-level counts but no dataset-level counts: counts_by_dataset must not be exposed,
        # but top-level counts should still be computed correctly via internal per-dataset aggregation.
        with aioresponses() as m:
            self.mock_authz_eval_result(m, self.dt_counts_eval_res)  # project-level counts
            self.mock_authz_eval_result(m, self.dt_bool_eval_res)  # dataset-level bool only
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        res_json = response.json()
        # per-dataset breakdown must not be exposed
        self.assertDictEqual(res_json["counts_by_dataset"], {})
        # top-level counts must still reflect per-dataset censorship
        self.assertEqual(res_json["counts"]["phenopacket"], 8)
        self.assertEqual(res_json["counts"]["individual"], 8)
        self.assertEqual(res_json["counts"]["biosample"], 0)
        self.assertEqual(res_json["counts"]["experiment"], 0)

    @staticmethod
    def chart_bins(overview_response: dict, field: str) -> dict[str, int]:
        return {b["label"]: b["value"] for b in overview_response["fields"][field]["data"] if b["label"] != "missing"}

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST_ROUNDING)
    def test_overview_count_rounding(self):
        # Threshold 5, rounding 5. Raw data: 8 phenopackets + individuals (6 MALE, 2 FEMALE), 2 biosamples,
        # 2 experiments.
        subtest_params: list[tuple[DTAccessLevel, dict[str, int], dict[str, int]]] = [
            # counts only: above-threshold counts are rounded (8 -> 10, MALE 6 -> 5); sub-threshold counts are 0 or
            # left out of the chart (FEMALE 2)
            ("counts", {"phenopacket": 10, "individual": 10, "biosample": 0, "experiment": 0}, {"MALE": 5}),
            # query:data: exact counts, no rounding
            ("full", {"phenopacket": 8, "individual": 8, "biosample": 2, "experiment": 2}, {"MALE": 6, "FEMALE": 2}),
        ]

        for params in subtest_params:
            with self.subTest(params=params):
                level, expected_counts, expected_sex_bins = params
                res = self.dt_get(level, self.url)
                self.assertEqual(res.status_code, status.HTTP_200_OK)
                res_json = res.json()
                self.assertDictEqual({e: res_json["counts"][e] for e in expected_counts}, expected_counts)
                self.assertDictEqual(self.chart_bins(res_json, "sex"), expected_sex_bins)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST_ROUNDING)
    def test_counts_by_dataset_rounding(self):
        # dataset_a has 8 phenopackets + individuals from setUp; add 9 to dataset_b.
        for i in range(9):
            individual = pa_m.Individual.objects.create(id=f"individual_ds_b_{i}", sex="FEMALE")
            ph_m.Phenopacket.objects.create(
                **ph_c.valid_phenopacket(
                    subject=individual,
                    meta_data=ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1),
                    id=f"phenopacket_ds_b_{i}",
                ),
                dataset=self.dataset_b,
            )

        ds_a, ds_b = str(self.id_ds_a), str(self.id_ds_b)

        # Dataset-level counts permission: each dataset is rounded on its own (8 -> 10, 9 -> 10).
        # The top-level count is the sum of the rounded dataset counts (20), not the rounded total (17 -> 15).
        # Thus, the total minus one dataset gives the other dataset's rounded count, not its exact count.
        res_json = self.dt_authz_counts_get(self.url).json()
        for ds in (ds_a, ds_b):
            self.assertEqual(res_json["counts_by_dataset"][ds]["phenopacket"], 10)
            self.assertEqual(res_json["counts_by_dataset"][ds]["individual"], 10)
        self.assertEqual(res_json["counts"]["phenopacket"], 20)
        self.assertEqual(res_json["counts"]["individual"], 20)

        # Project-level counts only: no per-dataset breakdown, but the top-level count is still built from the
        # rounded dataset counts.
        with aioresponses() as m:
            self.mock_authz_eval_result(m, self.dt_counts_eval_res)  # project-level counts
            self.mock_authz_eval_result(m, self.dt_bool_eval_res)  # dataset-level bool only
            res_json = self.client.get(self.url).json()
        self.assertDictEqual(res_json["counts_by_dataset"], {})
        self.assertEqual(res_json["counts"]["phenopacket"], 20)
        self.assertEqual(res_json["counts"]["individual"], 20)

        # query:data: exact counts for each dataset and in total.
        res_json = self.dt_authz_full_get(self.url).json()
        self.assertEqual(res_json["counts_by_dataset"][ds_a]["phenopacket"], 8)
        self.assertEqual(res_json["counts_by_dataset"][ds_b]["phenopacket"], 9)
        self.assertEqual(res_json["counts"]["phenopacket"], 17)
        self.assertEqual(res_json["counts"]["individual"], 17)


class DiscoveryOverviewTest2(AuthzAPITestCase):
    def setUp(self) -> None:
        self.url = "/api/discovery"
        # create only 2 individuals
        for i, ind in enumerate(VALID_INDIVIDUALS[:2]):
            ind_obj = pa_m.Individual.objects.create(**ind)
            md = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
            ph_m.Phenopacket.objects.create(id=f"phe-{i}", subject=ind_obj, meta_data=md)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_overview_response(self):
        # test overview response when individuals count < threshold
        response = self.dt_authz_counts_get(self.url)
        response_obj = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response_obj, dict)
        self.assertEqual(response_obj["counts"]["individual"], 0)  # below count threshold

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_overview_response_no_config(self):
        # test overview response when individuals count < threshold
        response = self.dt_authz_counts_get(self.url)
        response_obj = response.json()
        self.assertIsInstance(response_obj, dict)
        self.assertEqual(response_obj, dres.NO_PUBLIC_DATA_AVAILABLE)


class DiscoveryOverviewInvalidExtraPropsDataTypesListTest(AuthzAPITestCase):
    # individuals (count 8)
    def setUp(self) -> None:
        # create individuals including those who have not accepted data types
        for i, ind in enumerate(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_LIST):
            ind_obj = ph_m.Individual.objects.create(**ind)
            md = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
            ph_m.Phenopacket.objects.create(id=f"phe-{i}", subject=ind_obj, meta_data=md)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_EXTRA_PROPERTIES)
    def test_overview_response(self):
        # test overview response with passing TypeError exception

        response = self.dt_authz_counts_get("/api/discovery")
        response_obj = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response_obj, dict)

        self.assertEqual(response_obj["counts"]["phenopacket"], len(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT))  # 8
        self.assertEqual(response_obj["counts"]["individual"], len(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT))  # 8

        # the field name is present, but the keys are not (except 'missing')
        self.assertIn("baseline_creatinine", response_obj["fields"])
        self.assertIn("missing", response_obj["fields"]["baseline_creatinine"]["data"][-1]["label"])
        self.assertEqual(8, response_obj["fields"]["baseline_creatinine"]["data"][-1]["value"])
        # if we add support for an array values for the discovery fields response
        # then this assertion will fail, so far there is no support for it
        self.assertNotIn(100, [data["value"] for data in response_obj["fields"]["baseline_creatinine"]["data"]])


class DiscoveryOverviewInvalidExtraPropsDataTypesDictTest(AuthzAPITestCase):
    # phenopackets+individuals (count 8)
    # used to be individuals only, but with the new discovery endpoint we switched to being phenopackets-centric
    def setUp(self) -> None:
        # create individuals including those who have invalid extra properties types
        for i, ind in enumerate(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT):
            ind_obj = ph_m.Individual.objects.create(**ind)
            md = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
            ph_m.Phenopacket.objects.create(id=f"phe-{i}", subject=ind_obj, meta_data=md)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_EXTRA_PROPERTIES)
    def test_discovery_response(self):
        # test overview response with passing TypeError exception
        response = self.dt_authz_counts_get("/api/discovery")
        response_obj = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response_obj, dict)

        self.assertEqual(response_obj["counts"]["phenopacket"], len(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT))  # 8
        self.assertEqual(response_obj["counts"]["individual"], len(INDIVIDUALS_NOT_ACCEPTED_DATA_TYPES_DICT))  # 8

        # the field name is present, but the keys are not since they're of the wrong type; only 'missing'
        self.assertIn("baseline_creatinine", response_obj["fields"])
        self.assertIn("missing", response_obj["fields"]["baseline_creatinine"]["data"][-1]["label"])
        self.assertEqual(8, response_obj["fields"]["baseline_creatinine"]["data"][-1]["value"])


PHENOPACKET_0_LINKS = [{"label": "Study page", "url": "https://example.org/studies/phe-0"}]
BIOSAMPLE_0_LINKS = [
    {"label": "Sample page", "url": "https://example.org/samples/bs-0"},
    {"url": "https://example.org/bs-0"},
]


def make_two_individuals_with_phenopackets() -> tuple[str, str, list[pa_m.Individual], list[ph_m.Phenopacket]]:
    # create project + dataset
    p = ch_m.Project.objects.create(**ch_c.VALID_PROJECT_1)
    schema = KatsuDatasetModel(
        schema_version="1.0",
        title="Dataset 1",
        description="Test dataset",
        primary_contact=ch_c.VALID_DATASET_PRIMARY_CONTACT,
        project=str(p.identifier),
        identifier=str(uuid.uuid4()),
    )
    d = ch_m.Dataset.from_schema(schema)
    d.save()
    d.refresh_from_db()

    individuals = []
    phenopackets = []

    # create only 2 individuals
    for i, ind in enumerate(VALID_INDIVIDUALS[:2]):
        ind_obj = pa_m.Individual.objects.create(**ind)
        individuals.append(ind_obj)
        bios = []
        if i == 0:
            bios.append(
                ph_m.Biosample.objects.create(**{**ph_c.valid_biosample_1(ind_obj), "links": BIOSAMPLE_0_LINKS})
            )
        elif i == 1:
            bios.append(ph_m.Biosample.objects.create(**ph_c.valid_biosample_2(ind_obj)))

        md = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
        phe_obj = ph_m.Phenopacket.objects.create(
            id=f"phe-{i}",
            dataset=d,
            subject=ind_obj,
            meta_data=md,
            links=PHENOPACKET_0_LINKS if i == 0 else None,
        )
        phe_obj.biosamples.set(bios)
        phe_obj.save()

        if i == 0:
            # set up one phenotypic feature and one disease for the first phenopacket
            ph_m.PhenotypicFeature.objects.create(**ph_c.valid_phenotypic_feature(phenopacket=phe_obj))

            disease = ph_m.Disease.objects.create(**ph_c.VALID_DISEASE_1)
            phe_obj.diseases.set([disease])

        phenopackets.append(phe_obj)

        # create one experiment per biosample
        exp = exp_m.Experiment.objects.create(**exp_c.valid_experiment(biosample=bios[0], dataset=d, num_experiment=i))
        # create one experiment result per biosample
        exp_res = exp_m.ExperimentResult.objects.create(**exp_c.valid_experiment_result(num_exp_res=i))
        exp.experiment_results.set([exp_res])

    return str(p.identifier), str(d.identifier), individuals, phenopackets


class DiscoveryMatchesTest(AuthzAPITestCase):
    def setUp(self):
        self.url = reverse("discovery-matches")
        self.maxDiff = None

        self.csv_disease = "Spinocerebellar ataxia 1 (P25Y3M2D)"
        self.csv_cr_sub = "David Lougheed,David Lougheed"
        # biosample/link cells, as rendered in the CSV exports
        self.csv_bs0 = "katsu.biosample_id:1 [wall of urinary bladder]"
        self.csv_bs1 = "biosample_id:2 [urinary bladder]"
        self.csv_phe0_links = "Study page (https://example.org/studies/phe-0)"
        self.csv_bs0_links = "Sample page (https://example.org/samples/bs-0); https://example.org/bs-0"

    @staticmethod
    def exp_res_match_dict(biosample, phenopacket, num: int):
        return {
            "id": biosample.experiments.first().experiment_results.first().id,
            **exp_c.valid_experiment_result(num_exp_res=num),
            "genome_assembly_id": None,
            "url": None,
            "indices": [],
            "experiments": [biosample.experiments.first().id],
            "phenopacket": str(phenopacket.id),
            "links": [],
        }

    @staticmethod
    def exp_match_dict(biosample, phenopacket, num: int):
        return {
            "id": biosample.experiments.first().id,
            "description": f"Experimental design description for {num}",
            "experiment_type": "DNA Methylation",
            "experiment_ontology": {"id": "ontology:1", "label": "Ontology term 1"},
            "study_type": "Whole genome Sequencing",
            "molecule": "total RNA",  # doesn't make sense haha
            "molecule_ontology": {"id": "ontology:1", "label": "Ontology term 1"},
            "results": [DiscoveryMatchesTest.exp_res_match_dict(biosample, phenopacket, num)],
            "links": [],
            "biosample": str(biosample.id),
            "phenopacket": str(phenopacket.id),
        }

    @staticmethod
    def _rn_newline(x: str) -> str:
        return x.replace("\r\n", "\n").replace("\n", "\r\n")

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_empty_discovery(self):
        res = self.dt_authz_full_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
        self.assertDictEqual(res.json(), {"message": "No public data available."})

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_empty_matches(self):
        res = self.dt_authz_full_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertDictEqual(
            res.json(),
            {
                "results_entity": "phenopacket",
                "results": [],
                "pagination": {
                    "page": 0,
                    "page_size": 25,
                    "total": 0,
                },
            },
        )

    def assertErrorRes(
        self, res, error_text: str, is_csv_response: bool = False, code: int = status.HTTP_400_BAD_REQUEST, **kwargs
    ):
        self.assertEqual(res.status_code, code)

        if is_csv_response:
            r = csv.DictReader(io.StringIO(res.content.decode("utf-8")))
            res_dict = next(r)
            self.assertDictEqual(
                res_dict,
                {
                    k: str(v)
                    for k, v in {
                        "code": code,
                        "message": "Bad Request",
                        "errors": json.dumps([{"message": error_text}], indent=None).strip(),
                        "timestamp": res_dict["timestamp"],
                        **kwargs,
                    }.items()
                },
            )
        else:
            res_json = res.json()
            self.assertDictEqual(
                res_json,
                {
                    "code": code,
                    "message": "Bad Request",
                    "errors": [{"message": error_text}],
                    "timestamp": res_json["timestamp"],
                    **kwargs,
                },
            )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_bad_pagination_non_int_page(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_page_size=1&_page=one")
        self.assertErrorRes(res, "bad page")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_bad_pagination_non_int_page_size(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_page_size=one&_page=1")
        self.assertErrorRes(res, "bad page size")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_bad_pagination_too_large_page(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_page_size=1&_page=2")
        self.assertErrorRes(res, "bad page")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_bad_response_type(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=bad")
        self.assertErrorRes(res, "bad response format")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_response_type_mismatch(self):
        make_two_individuals_with_phenopackets()
        for fmt, accept in [("csv", "application/json"), ("json", "text/csv")]:
            with self.subTest(params=(fmt, accept)):
                res = self.dt_authz_full_get(f"{self.url}?_format={fmt}", headers={"Accept": accept})
                self.assertErrorRes(
                    res,
                    "mismatch between accepted and specified response formats",
                    is_csv_response=accept.endswith("csv"),
                    code=status.HTTP_406_NOT_ACCEPTABLE,
                    message="Not Acceptable",
                )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_default_format_falls_back_to_xlsx(self):
        # No _format param, and Accept header only allows XLSX --> should default to xlsx response format.
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(self.url, headers={"Accept": XLSX_MEDIA_TYPE})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res["Content-Type"], XLSX_MEDIA_TYPE)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_json_responses_phenopackets(self):
        p, d, individuals, phenopackets = make_two_individuals_with_phenopackets()

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()

        full_res = {
            "results_entity": "phenopacket",
            "results": [
                {
                    "id": "phe-0",
                    "subject": str(individuals[0].id),
                    "links": PHENOPACKET_0_LINKS,
                    "biosamples": [
                        {
                            "id": str(bs0.id),
                            "individual_id": str(phenopackets[0].subject_id),
                            "experiments": [self.exp_match_dict(bs0, phenopackets[0], 0)],
                            "phenopacket": str(phenopackets[0].id),
                            "links": BIOSAMPLE_0_LINKS,
                        }
                    ],
                    "project": p,
                    "dataset": d,
                },
                {
                    "id": "phe-1",
                    "subject": str(individuals[1].id),
                    "links": [],
                    "biosamples": [
                        {
                            "id": str(bs1.id),
                            "individual_id": str(phenopackets[1].subject_id),
                            "experiments": [self.exp_match_dict(bs1, phenopackets[1], 1)],
                            "phenopacket": str(phenopackets[1].id),
                            "links": [],
                        }
                    ],
                    "project": p,
                    "dataset": d,
                },
            ],
            "pagination": {
                "page": 0,
                "page_size": 25,
                "total": 2,
            },
        }

        full_response_page_sizes = [None, 2, 25, 0]  # page sizes

        for page_size in full_response_page_sizes:
            with self.subTest(params=(page_size,)):
                res = self.dt_authz_full_get(
                    f"{self.url}?_page_size={page_size}" if page_size is not None else self.url
                )
                self.assertEqual(res.status_code, status.HTTP_200_OK)
                expected_res = deepcopy(full_res)
                expected_res["pagination"]["page_size"] = page_size if page_size is not None else DEFAULT_PAGE_SIZE
                self.assertDictEqual(res.json(), expected_res)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_json_responses_phenopackets_pagination(self):
        p, d, individuals, phenopackets = make_two_individuals_with_phenopackets()

        res = self.dt_authz_full_get(f"{self.url}?_page_size=1&_page=1")
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        bs1 = phenopackets[1].biosamples.first()

        self.assertDictEqual(
            res.json(),
            {
                "results_entity": "phenopacket",
                "results": [
                    {
                        "id": "phe-1",
                        "subject": str(individuals[1].id),
                        "links": [],
                        "biosamples": [
                            {
                                "id": str(bs1.id),
                                "individual_id": str(phenopackets[1].subject_id),
                                "experiments": [self.exp_match_dict(bs1, phenopackets[1], 1)],
                                "phenopacket": str(phenopackets[1].id),
                                "links": [],
                            }
                        ],
                        "project": p,
                        "dataset": d,
                    },
                ],
                "pagination": {
                    "page": 1,
                    "page_size": 1,
                    "total": 2,
                },
            },
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_json_responses_individuals(self):
        p, d, individuals, phenopackets = make_two_individuals_with_phenopackets()

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()

        res = self.dt_authz_full_get(f"{self.url}?_entity=individual")
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.assertDictEqual(
            res.json(),
            {
                "results_entity": "individual",
                "results": [
                    {
                        "id": VALID_INDIVIDUALS[1]["id"],
                        "links": [],
                        "biosamples": [
                            {
                                "id": str(bs1.id),
                                "individual_id": str(phenopackets[1].subject_id),
                                "experiments": [self.exp_match_dict(bs1, phenopackets[1], 1)],
                                "phenopacket": str(phenopackets[1].id),
                                "links": [],
                            }
                        ],
                        "phenopackets": [
                            {
                                "biosamples": [
                                    {
                                        "id": str(phenopackets[1].biosamples.first().id),
                                        "individual_id": str(phenopackets[1].subject_id),
                                        "experiments": [self.exp_match_dict(bs1, phenopackets[1], 1)],
                                        "phenopacket": str(phenopackets[1].id),
                                        "links": [],
                                    }
                                ],
                                "id": "phe-1",
                                "subject": str(individuals[1].id),
                                "links": [],
                            },
                        ],
                        "project": p,
                        "dataset": d,
                    },
                    {
                        "id": VALID_INDIVIDUALS[0]["id"],
                        "links": PHENOPACKET_0_LINKS,
                        "biosamples": [
                            {
                                "id": str(bs0.id),
                                "individual_id": str(phenopackets[0].subject_id),
                                "experiments": [self.exp_match_dict(bs0, phenopackets[0], 0)],
                                "phenopacket": str(phenopackets[0].id),
                                "links": BIOSAMPLE_0_LINKS,
                            }
                        ],
                        "phenopackets": [
                            {
                                "biosamples": [
                                    {
                                        "id": str(phenopackets[0].biosamples.first().id),
                                        "individual_id": str(phenopackets[0].subject_id),
                                        "experiments": [self.exp_match_dict(bs0, phenopackets[0], 0)],
                                        "phenopacket": str(phenopackets[0].id),
                                        "links": BIOSAMPLE_0_LINKS,
                                    }
                                ],
                                "id": "phe-0",
                                "subject": str(individuals[0].id),
                                "links": PHENOPACKET_0_LINKS,
                            },
                        ],
                        "project": p,
                        "dataset": d,
                    },
                ],
                "pagination": {
                    "page": 0,
                    "page_size": 25,
                    "total": 2,
                },
            },
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_json_responses_experiments(self):
        p, d, individuals, phenopackets = make_two_individuals_with_phenopackets()

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()

        res = self.dt_authz_full_get(f"{self.url}?_entity=experiment")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertDictEqual(
            res.json(),
            {
                "results_entity": "experiment",
                "results": [
                    {**self.exp_match_dict(bs0, phenopackets[0], 0), "project": p, "dataset": d},
                    {**self.exp_match_dict(bs1, phenopackets[1], 1), "project": p, "dataset": d},
                ],
                "pagination": {
                    "page": 0,
                    "page_size": 25,
                    "total": 2,
                },
            },
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_json_responses_experiment_results(self):
        p, d, individuals, phenopackets = make_two_individuals_with_phenopackets()

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()

        res = self.dt_authz_full_get(f"{self.url}?_entity=experiment_result")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertDictEqual(
            res.json(),
            {
                "results_entity": "experiment_result",
                "results": [
                    {**self.exp_res_match_dict(bs0, phenopackets[0], 0), "project": p, "dataset": d},
                    {**self.exp_res_match_dict(bs1, phenopackets[1], 1), "project": p, "dataset": d},
                ],
                "pagination": {
                    "page": 0,
                    "page_size": 25,
                    "total": 2,
                },
            },
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_phenopackets(self):
        p, d, _individuals, _phenopackets = make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=csv")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        sp = "Homo sapiens"
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""Id,Subject id,Subject sex,Subject taxonomy,Biosamples,Diseases,Created by,Submitted by,Dataset,Links
phe-0,ind:NA19648,FEMALE,{sp},{self.csv_bs0},{self.csv_disease},{self.csv_cr_sub},{d},{self.csv_phe0_links}
phe-1,ind:HG00096,MALE,{sp},{self.csv_bs1},,{self.csv_cr_sub},{d},
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_phenopackets_selected_fields(self):
        p, d, _individuals, _phenopackets = make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_fields=id,subject_id")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                """Id,Subject id
phe-0,ind:NA19648
phe-1,ind:HG00096
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_phenopackets_unknown_field(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_fields=id,not_a_real_field")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_xlsx_responses_phenopackets(self):
        p, d, _individuals, _phenopackets = make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=xlsx")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        sp = "Homo sapiens"
        wb = openpyxl.load_workbook(io.BytesIO(res.content))
        ws = wb.active
        rows = [[c.value for c in row] for row in ws.iter_rows()]
        self.assertEqual(
            rows,
            [
                [
                    "Id",
                    "Subject id",
                    "Subject sex",
                    "Subject taxonomy",
                    "Biosamples",
                    "Diseases",
                    "Created by",
                    "Submitted by",
                    "Dataset",
                    "Links",
                ],
                [
                    "phe-0",
                    "ind:NA19648",
                    "FEMALE",
                    sp,
                    "katsu.biosample_id:1 [wall of urinary bladder]",
                    self.csv_disease,
                    "David Lougheed",
                    "David Lougheed",
                    d,
                    "Study page (https://example.org/studies/phe-0)",
                ],
                [
                    "phe-1",
                    "ind:HG00096",
                    "MALE",
                    sp,
                    "biosample_id:2 [urinary bladder]",
                    None,
                    "David Lougheed",
                    "David Lougheed",
                    d,
                    None,
                ],
            ],
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_xlsx_responses_phenopackets_selected_fields(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=xlsx&_fields=id,subject_id")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        wb = openpyxl.load_workbook(io.BytesIO(res.content))
        ws = wb.active
        rows = [[c.value for c in row] for row in ws.iter_rows()]
        self.assertEqual(rows, [["Id", "Subject id"], ["phe-0", "ind:NA19648"], ["phe-1", "ind:HG00096"]])

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_xlsx_responses_phenopackets_unknown_field(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=xlsx&_fields=id,not_a_real_field")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_matches_export_fields(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get("/api/discovery_matches_export_fields")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        keys = [f["key"] for f in res.json()]
        self.assertEqual(
            keys,
            [
                "id",
                "subject_id",
                "subject_sex",
                "subject_taxonomy",
                "biosamples",
                "diseases",
                "created_by",
                "submitted_by",
                "dataset",
                "links",
            ],
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_matches_export_fields_entity(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get("/api/discovery_matches_export_fields?_entity=individual")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        keys = [f["key"] for f in res.json()]
        self.assertEqual(
            keys,
            [
                "id",
                "sex",
                "date_of_birth",
                "taxonomy",
                "karyotypic_sex",
                "age",
                "diseases",
                "biosamples",
                "links",
                "created",
                "updated",
            ],
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_matches_export_fields_invalid_entity(self):
        res = self.dt_authz_full_get("/api/discovery_matches_export_fields?_entity=does-not-exist")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_matches_export_fields_forbidden(self):
        res = self.dt_authz_counts_get("/api/discovery_matches_export_fields")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_phenopackets_pagination(self):
        p, d, _individuals, _phenopackets = make_two_individuals_with_phenopackets()
        # also (at the same time) test that accept works with unspecified format:
        res = self.dt_authz_full_get(f"{self.url}?_page_size=1&_page=1", headers={"Accept": "text/csv"})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""Id,Subject id,Subject sex,Subject taxonomy,Biosamples,Diseases,Created by,Submitted by,Dataset,Links
phe-1,ind:HG00096,MALE,Homo sapiens,biosample_id:2 [urinary bladder],,{self.csv_cr_sub},{d},
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_individuals(self):
        _p, _d, [i0, i1], _phenopackets = make_two_individuals_with_phenopackets()

        ts0 = f"{_iso(i0.created)},{_iso(i0.updated)}"
        ts1 = f"{_iso(i1.created)},{_iso(i1.updated)}"

        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_entity=individual")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""Id,Sex,Date of birth,Taxonomy,Karyotypic sex,Age,Diseases,Biosamples,Links,Created,Updated
ind:HG00096,MALE,1924-03-29,Homo sapiens,XY,P97Y,,{self.csv_bs1},,{ts1}
ind:NA19648,FEMALE,1993-10-04,Homo sapiens,XX,P28Y,{self.csv_disease},{self.csv_bs0},{self.csv_phe0_links},{ts0}
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_biosamples(self):
        _p, _d, _, phenopackets = make_two_individuals_with_phenopackets()

        hdr = (
            "Id,Description,Sampled tissue,Time of collection,Histological diagnosis,Extra properties,Created,Updated,"
            "Individual,Links"
        )

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()
        cruds0 = f"{_iso(bs0.created)},{_iso(bs0.updated)},{phenopackets[0].subject.id},{self.csv_bs0_links}"
        cruds1 = f"{_iso(bs1.created)},{_iso(bs1.updated)},{phenopackets[1].subject.id},"

        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_entity=biosample")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""{hdr}
{bs1.id},This is a test biosample.,urinary bladder,P45Y,Infiltrating Urothelial Carcinoma,Material: NA,{cruds1}
{bs0.id},This is a test biosample.,wall of urinary bladder,P45Y,Infiltrating Urothelial Carcinoma,Material: NA,{cruds0}
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_experiments(self):
        _p, _d, _, phenopackets = make_two_individuals_with_phenopackets()

        hdr = (
            "Id,Study type,Experiment type,Molecule,Library strategy,Library source,Library selection,Library layout,"
            "Created,Updated,Biosample,Individual,Links"
        )

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()
        exp0 = bs0.experiments.first()
        exp1 = bs1.experiments.first()
        cruds0 = f"{_iso(exp0.created)},{_iso(exp0.updated)},{bs0.id},{phenopackets[0].subject.id},"
        cruds1 = f"{_iso(exp1.created)},{_iso(exp1.updated)},{bs1.id},{phenopackets[1].subject.id},"

        # Empty CSV
        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_entity=experiment")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""{hdr}
experiment:0,Whole genome Sequencing,DNA Methylation,total RNA,Bisulfite-Seq,Genomic,PCR,Single,{cruds0}
experiment:1,Whole genome Sequencing,DNA Methylation,total RNA,Bisulfite-Seq,Genomic,PCR,Single,{cruds1}
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_a_few_csv_responses_experiment_results(self):
        _p, _d, _, phenopackets = make_two_individuals_with_phenopackets()

        bs0 = phenopackets[0].biosamples.first()
        bs1 = phenopackets[1].biosamples.first()
        er0 = bs0.experiments.first().experiment_results.first().id
        er1 = bs1.experiments.first().experiment_results.first().id

        hdr = (
            "Id,Description,Filename,Url,Genome assembly id,File format,Data output type,Usage,Creation date,"
            "Created by,Links"
        )

        # Empty CSV
        res = self.dt_authz_full_get(f"{self.url}?_format=csv&_entity=experiment_result")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.content.decode("utf-8"),
            self._rn_newline(
                f"""{hdr}
{er0},Test Experiment result 0,00.vcf.gz,,,VCF,Derived data,download,2021-06-28,admin,
{er1},Test Experiment result 1,01.vcf.gz,,,VCF,Derived data,download,2021-06-28,admin,
"""
            ),  # CSVs use \r\n line endings here
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_pcgl_manifest_response_experiment_results(self):
        _p, _d, _, phenopackets = make_two_individuals_with_phenopackets()
        er0 = phenopackets[0].biosamples.first().experiments.first().experiment_results.first()
        er1 = phenopackets[1].biosamples.first().experiments.first().experiment_results.first()

        res = self.dt_authz_full_get(f"{self.url}?_format=pcgl_manifest&_entity=experiment_result")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res["Content-Type"], "text/tab-separated-values")
        rows = list(csv.reader(io.StringIO(res.content.decode("utf-8")), delimiter="\t"))
        self.assertEqual(len(rows), 3)  # header + 2 rows
        self.assertEqual(len(rows[0]), 11)
        self.assertEqual({dict(zip(rows[0], r))["fileUuid"] for r in rows[1:]}, {er0.identifier, er1.identifier})

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_pcgl_manifest_response_wrong_entity(self):
        make_two_individuals_with_phenopackets()
        res = self.dt_authz_full_get(f"{self.url}?_format=pcgl_manifest&_entity=phenopacket")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)


class DiscoveryUIHintsTest(AuthzAPITestCase):
    def setUp(self):
        self.url = reverse("discovery-ui-hints")

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_empty_discovery(self):
        res = self.dt_authz_counts_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_bad_scope(self):
        res = self.dt_authz_counts_get(f"{self.url}?project=does-not-exist")
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(res.json()["message"], "Not Found")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_empty_entities_with_data(self):
        res = self.dt_authz_counts_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertListEqual(res.json()["entities_with_data"], [])

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_few_entities(self):
        # create only 2 individuals
        make_two_individuals_with_phenopackets()

        # -------------------------------------------------------------------------------

        # With bool/counts, this is below the censorship threshold, so we get no entities with data.
        # With full data access, we can learn we have all entity tyoes.

        res = self.dt_authz_bool_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertListEqual(res.json()["entities_with_data"], [])

        res = self.dt_authz_counts_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertListEqual(res.json()["entities_with_data"], [])

        res = self.dt_authz_full_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertSetEqual(
            set(res.json()["entities_with_data"]),
            {"phenopacket", "individual", "biosample", "experiment", "experiment_result"},
        )

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_many_entities(self):
        for i, ind in enumerate(VALID_INDIVIDUALS):
            ind_obj = pa_m.Individual.objects.create(**ind)
            md = ph_m.MetaData.objects.create(**ph_c.VALID_META_DATA_1)
            ph_m.Phenopacket.objects.create(id=f"phe-{i}", subject=ind_obj, meta_data=md)

        # -------------------------------------------------------------------------------

        # Since we have many entities (and are now above the censorship threshold), we should now get entities_with_data
        # being "complete" in all authorization cases:

        res = self.dt_authz_bool_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertSetEqual(set(res.json()["entities_with_data"]), {"phenopacket", "individual"})

        res = self.dt_authz_counts_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertSetEqual(set(res.json()["entities_with_data"]), {"phenopacket", "individual"})

        res = self.dt_authz_full_get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertSetEqual(set(res.json()["entities_with_data"]), {"phenopacket", "individual"})


class DiscoverySchemaTest(AuthzAPITestCase):
    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discover_schema(self):
        response = self.dt_authz_counts_get(reverse("discovery-schema"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), DISCOVERY_SCHEMA)


class DiscoveryRulesTest(AuthzAPITestCase, ScopedDiscoveryTestCase):
    def setUp(self):
        self.url = reverse("discovery-rules")

    @override_settings(CONFIG_PUBLIC=DISCOVERY_CONFIG_TEST)
    def test_discovery_rules(self):
        # Node scope
        # SCOPE: whole node
        response = self.dt_authz_counts_get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), DISCOVERY_CONFIG_TEST.rules.model_dump(mode="json"))

        # PROJECTS
        response_p_a = self.dt_authz_counts_get(f"{self.url}?project={self.id_proj_a}")
        self.assertEqual(response_p_a.status_code, status.HTTP_200_OK)
        # node discovery fallback:
        self.assertEqual(response_p_a.json(), DISCOVERY_CONFIG_TEST.rules.model_dump(mode="json"))

        response_p_b = self.dt_authz_counts_get(f"{self.url}?project={self.id_proj_b}")
        self.assertEqual(response_p_b.status_code, status.HTTP_200_OK)
        self.assertEqual(response_p_b.json(), self.project_b.discovery.rules.model_dump(mode="json"))

        # Dataset scope
        response_d_a = self.dt_authz_counts_get(f"{self.url}?dataset={self.id_ds_a}")
        self.assertEqual(response_d_a.status_code, status.HTTP_200_OK)
        self.assertEqual(response_d_a.json(), self.dataset_a.discovery.rules.model_dump(mode="json"))

        response_d_b = self.dt_authz_counts_get(f"{self.url}?dataset={self.id_ds_b}")
        self.assertEqual(response_d_b.status_code, status.HTTP_200_OK)
        self.assertEqual(response_d_b.json(), self.project_b.discovery.rules.model_dump(mode="json"))

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_discovery_exp_1(self):
        # Node scope not configured
        response = self.dt_authz_none_get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # no permissions -> rules for no permissions
        self.assertEqual(response.json(), RULES_NO_PERMISSIONS.model_dump(mode="json"))

    @override_settings(CONFIG_PUBLIC=DiscoveryConfig())
    def test_discovery_exp_2(self):
        # Node scope not configured
        response = self.dt_authz_counts_get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # no config -> rules for no permissions
        self.assertEqual(response.json(), RULES_NO_PERMISSIONS.model_dump(mode="json"))

        response_exp = self.dt_authz_counts_get(f"{self.url}?project={self.id_proj_a}&dataset={self.id_ds_b}")
        self.assertEqual(response_exp.status_code, status.HTTP_404_NOT_FOUND)
