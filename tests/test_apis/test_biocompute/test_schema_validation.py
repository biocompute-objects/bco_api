#!/usr/bin/env python3

"""IEEE 2791 schema validation

Tests for BcoValidator, and for the validation report that
objects/drafts/create/ and objects/drafts/modify/ now return. Drafts are
saved whether or not they are valid; the report says what would block
publishing.
"""

from copy import deepcopy
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from biocompute.models import Bco
from biocompute.services import BcoValidator, local_schema_path
from tests.fixtures.testing_bcos import BCO_000001_DRAFT, NOPUB_000001_DRAFT

DATASET_1_2_0 = "http://www.w3id.org/biocompute/extension_domain/1.2.0/" \
    "dataset/dataset_extension.json"
SPEC_VERSION = "https://w3id.org/ieee/ieee-2791-schema/2791object.json"


def validate(bco):
    _, results = BcoValidator().parse_and_validate(bco).popitem()
    return results


class BcoValidatorTestCase(SimpleTestCase):

    def test_valid_bco(self):
        results = validate(BCO_000001_DRAFT)
        self.assertTrue(results["valid"])
        self.assertEqual(results["number_of_errors"], 0)
        self.assertEqual(results["errors"], [])

    def test_missing_required_field_is_named(self):
        bco = deepcopy(BCO_000001_DRAFT)
        del bco["usability_domain"]
        results = validate(bco)
        self.assertFalse(results["valid"])
        record = results["errors"][0]
        self.assertEqual(record["keyword"], "required")
        self.assertEqual(record["missing"], ["usability_domain"])

    def test_error_record_locates_the_problem(self):
        bco = deepcopy(BCO_000001_DRAFT)
        bco["provenance_domain"]["contributors"][0]["contribution"] = ["chef"]
        record = validate(bco)["errors"][0]
        self.assertEqual(
            record["path"], "provenance_domain.contributors[0].contribution[0]"
        )
        self.assertEqual(
            record["pointer"], "/provenance_domain/contributors/0/contribution/0"
        )
        self.assertEqual(record["domain"], "provenance_domain")
        self.assertEqual(record["keyword"], "enum")

    def test_legacy_error_detail_format(self):
        bco = deepcopy(BCO_000001_DRAFT)
        bco["provenance_domain"]["contributors"][0]["contribution"] = ["chef"]
        detail = validate(bco)["error_detail"][0]
        self.assertTrue(detail.startswith(
            "[provenance_domain][contributors][0][contribution][0]: "
        ))

    def test_extension_is_validated(self):
        """Extensions used to be skipped entirely."""

        bco = deepcopy(BCO_000001_DRAFT)
        bco["extension_domain"] = [{
            "extension_schema": DATASET_1_2_0,
            "dataset_extension": {"bogus": 1},
        }]
        results = validate(bco)
        self.assertFalse(results["valid"])
        paths = {e["path"] for e in results["errors"]}
        self.assertIn("extension_domain[0].dataset_extension", paths)

    def test_unknown_extension_schema_is_a_warning(self):
        bco = deepcopy(BCO_000001_DRAFT)
        bco["extension_domain"] = [
            {"extension_schema": "https://example.org/custom.json", "x": 1}
        ]
        results = validate(bco)
        self.assertTrue(results["valid"])
        self.assertEqual(len(results["warnings"]), 1)
        self.assertIn("extension_domain[0]", results["warnings"][0])

    def test_unsupported_spec_version_is_an_error(self):
        bco = deepcopy(BCO_000001_DRAFT)
        bco["spec_version"] = "https://example.org/schema.json"
        results = validate(bco)
        self.assertFalse(results["valid"])
        self.assertEqual(results["errors"][0]["path"], "spec_version")

    def test_schemas_are_never_fetched_remotely(self):
        """The schema URI comes from the client; fetching it is SSRF."""

        self.assertIsNone(local_schema_path("http://169.254.169.254/latest"))
        self.assertIsNone(local_schema_path("https://example.org/x.json"))
        bco = deepcopy(BCO_000001_DRAFT)
        bco["spec_version"] = "http://169.254.169.254/latest"
        bco["extension_domain"] = [
            {"extension_schema": "http://169.254.169.254/ext", "x": 1}
        ]
        with mock.patch("biocompute.services.jsonref.load_uri") as load_uri:
            load_uri.side_effect = AssertionError("must not load")
            validate(bco)  # Base schema is already cached locally.
        for call in load_uri.call_args_list:
            self.assertTrue(call.args[0].startswith("file://"))

    def test_missing_spec_version_does_not_crash(self):
        bco = deepcopy(BCO_000001_DRAFT)
        del bco["spec_version"]
        results = validate(bco)
        self.assertEqual(results["errors"][0]["missing"], ["spec_version"])

    def test_non_object_contents(self):
        results = validate(["not", "a", "bco"])
        self.assertFalse(results["valid"])
        self.assertEqual(results["errors"][0]["keyword"], "type")


class DraftValidationReportTestCase(TestCase):
    fixtures = ['tests/fixtures/test_data']

    def setUp(self):
        self.client = APIClient()
        token = Token.objects.get(user=User.objects.get(username="tester"))
        self.client.credentials(HTTP_AUTHORIZATION='Token ' + token.key)

    def test_create_valid_draft_reports_valid(self):
        contents = deepcopy(BCO_000001_DRAFT)
        del contents["object_id"]
        response = self.client.post(
            '/api/objects/drafts/create/',
            [{"prefix": "BCO", "contents": contents}],
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        validation = response.json()[0]["data"]["validation"]
        self.assertTrue(validation["valid"], validation["errors"])

    def test_create_incomplete_draft_is_saved_with_report(self):
        response = self.client.post(
            '/api/objects/drafts/create/',
            [{"prefix": "BCO", "contents": {"spec_version": SPEC_VERSION}}],
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()[0]
        self.assertEqual(result["request_status"], "SUCCESS")
        self.assertTrue(Bco.objects.filter(object_id=result["identifier"]).exists())
        validation = result["data"]["validation"]
        self.assertFalse(validation["valid"])
        self.assertGreater(validation["number_of_errors"], 0)
        self.assertIn("schema error", result["message"])

    def test_create_rejects_non_object_contents(self):
        response = self.client.post(
            '/api/objects/drafts/create/',
            [{"prefix": "BCO", "contents": ["not", "a", "bco"]}],
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()[0]["request_status"], "REJECTED")

    def test_create_rejects_empty_list(self):
        response = self.client.post(
            '/api/objects/drafts/create/', [], format='json'
        )
        self.assertEqual(response.status_code, 400)

    def test_modify_reports_validation(self):
        contents = deepcopy(NOPUB_000001_DRAFT)
        del contents["usability_domain"]
        response = self.client.post(
            '/api/objects/drafts/modify/',
            [{"object_id": contents["object_id"], "contents": contents}],
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        validation = response.json()[0]["data"]["validation"]
        self.assertFalse(validation["valid"])
        self.assertEqual(validation["errors"][0]["missing"], ["usability_domain"])

    def test_modify_draft_without_provenance_domain(self):
        """Used to fail with a 500 stamping provenance_domain.modified."""

        object_id = NOPUB_000001_DRAFT["object_id"]
        contents = {"object_id": object_id, "spec_version": SPEC_VERSION}
        response = self.client.post(
            '/api/objects/drafts/modify/',
            [{"object_id": object_id, "contents": contents}],
            format='json',
        )
        self.assertEqual(response.status_code, 200)

    def test_modify_rejects_mismatched_object_ids(self):
        """Permission is checked on object_id, but contents.object_id is the
        BCO that gets overwritten."""

        target_id = "http://127.0.0.1:8000/BCO_000004/DRAFT"
        before = Bco.objects.get(object_id=target_id).contents
        contents = deepcopy(NOPUB_000001_DRAFT)
        contents["object_id"] = target_id
        response = self.client.post(
            '/api/objects/drafts/modify/',
            [{"object_id": NOPUB_000001_DRAFT["object_id"], "contents": contents}],
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Bco.objects.get(object_id=target_id).contents, before)
