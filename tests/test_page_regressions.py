import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.auth import upsert_staff
from app.db import persist
from app.main import app
from app.schema import Invoice
from scripts.generate_samples import sample
from tests.test_staff_access import PASSWORD, sign_in


class PageRegressionTests(unittest.TestCase):
    def test_review_renders_stored_lines_and_failed_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"GST_DB_PATH": str(Path(directory) / "pages.sqlite3"),
                                         "EXTRACTION_MODE": "sample"}), TestClient(app) as client:
                upsert_staff("page-tests", PASSWORD, [1, 2])
                self.assertEqual(sign_in(client, "page-tests").status_code, 303)
                values = sample(1)
                good = persist(1, 2, "good.pdf", b"%PDF-test", "", "PDF text", "sample",
                               Invoice.model_validate(values), [])
                failed = persist(1, 2, "failed.pdf", b"%PDF-test", "", "Read failed", "skipped",
                                 None, [("DOCUMENT_READ", "Could not read this file.")])
                for document_id in (good, failed):
                    page = client.get(f"/invoices/{document_id}")
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('name="line_description"', page.text)
                self.assertIn(values["lines"][0]["description"], client.get(f"/invoices/{good}").text)
                self.assertIn("DOCUMENT_READ", client.get(f"/invoices/{failed}").text)

    def test_dashboard_search_and_status_are_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"GST_DB_PATH": str(Path(directory) / "filters.sqlite3"),
                                         "EXTRACTION_MODE": "sample"}), TestClient(app) as client:
                upsert_staff("page-tests", PASSWORD, [1, 2])
                sign_in(client, "page-tests")
                for client_id, year_id, number in ((1, 2, "ABC-1"), (1, 1, "ABC-2"), (2, 2, "ABC-3")):
                    invoice = Invoice.model_validate({**sample(1), "invoice_number": number})
                    persist(client_id, year_id, f"{number}.pdf", b"%PDF-test", "", "PDF text", "sample", invoice, [])
                page = client.get("/dashboard", params={"client_id": 1, "year_id": 2, "q": "abc", "status": "ready"})
                self.assertEqual(page.status_code, 200)
                self.assertIn("ABC-1", page.text)
                self.assertNotIn("ABC-2", page.text)
                self.assertNotIn("ABC-3", page.text)
                empty = client.get("/dashboard", params={"client_id": 1, "year_id": 2, "status": "approved"})
                self.assertIn("No invoices match", empty.text)
