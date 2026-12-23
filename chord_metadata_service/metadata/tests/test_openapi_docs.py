import json

from django.test import SimpleTestCase
from django.urls import reverse


class OpenApiDocsTest(SimpleTestCase):
    def test_docs_returns_200_with_api_in_title(self):
        response = self.client.get(reverse("swagger-ui"))

        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.content.decode(), r"<title>[^<]*\bAPI\b[^<]*</title>")

    def test_schema_returns_openapi_document(self):
        response = self.client.get(reverse("schema"), HTTP_ACCEPT="application/vnd.oai.openapi+json")

        self.assertEqual(response.status_code, 200)
        self.assertIn("openapi", json.loads(response.content))
