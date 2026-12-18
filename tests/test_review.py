import importlib.util
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from app.db import connect, initialize, persist
from app.review import ReviewConflict, save_review
from app.schema import Invoice
from scripts.generate_samples import invoice_rows, sample, write_text_pdf


class ReviewTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {
            "GST_DB_PATH": str(Path(directory.name) / "review.sqlite3"),
            "EXTRACTION_MODE": "sample",
        })
        env.start()
        self.addCleanup(env.stop)
        initialize()

    def upload(self, values=None, client=1, year=2, errors=()):
        invoice = Invoice.model_validate(values) if values else None
        return persist(client, year, "invoice.pdf", b"%PDF-source", "original extracted text",
                       "PDF text", "sample", invoice, errors)

    def review(self, document_id):
        with connect() as db:
            return db.execute("SELECT * FROM document_review WHERE document_id=?", (document_id,)).fetchone()

    def issue_codes(self, document_id):
        with connect() as db:
            return {row["code"] for row in db.execute(
                "SELECT code FROM validation_results WHERE document_id=?", (document_id,)
            )}

    def test_edit_corrects_failed_rule_then_approval_locks_invoice(self):
        values = sample(1)
        document_id = self.upload({**values, "grand_total": "1.00"})
        self.assertIn("GRAND_TOTAL", self.issue_codes(document_id))

        self.assertEqual(save_review(document_id, 0, Invoice.model_validate(values), "save"), [])
        saved = self.review(document_id)
        self.assertEqual((saved["status"], saved["revision"]), ("ready", 1))
        self.assertFalse(self.issue_codes(document_id))

        with self.assertRaises(ReviewConflict):
            save_review(document_id, 0, Invoice.model_validate(values), "approve")

        self.assertEqual(save_review(document_id, 1, Invoice.model_validate(values), "approve"), [])
        approved = self.review(document_id)
        self.assertEqual((approved["status"], approved["revision"]), ("approved", 2))
        self.assertTrue(approved["approved_at"])
        with self.assertRaises(ReviewConflict):
            save_review(document_id, 2, Invoice.model_validate(sample(2)), "save")

        with connect() as db:
            invoice = db.execute("SELECT * FROM invoices WHERE document_id=?", (document_id,)).fetchone()
            source = db.execute("SELECT content, extracted_text FROM documents WHERE id=?", (document_id,)).fetchone()
            events = db.execute(
                "SELECT details FROM audit_history WHERE document_id=? ORDER BY id", (document_id,),
            ).fetchall()
        self.assertEqual(invoice["grand_total"], values["grand_total"])
        self.assertEqual(tuple(source), (b"%PDF-source", "original extracted text"))
        self.assertGreaterEqual(len(events), 4)
        audit_details = " ".join(event["details"] for event in events[2:])
        self.assertIn("grand_total", audit_details)
        self.assertIn(values["grand_total"], audit_details)

    def test_failed_approval_keeps_validated_edit_in_review(self):
        values = sample(1)
        document_id = self.upload(values)
        bad = Invoice.model_validate({**values, "grand_total": "1.00"})
        issues = save_review(document_id, 0, bad, "approve")
        self.assertIn("GRAND_TOTAL", {code for code, _ in issues})
        review = self.review(document_id)
        self.assertEqual(review["status"], "review_needed")
        self.assertIsNone(review["approved_at"])

    def test_duplicate_recheck_and_client_year_boundaries(self):
        values = sample(1)
        original = self.upload(values)
        later = self.upload({**values, "invoice_number": values["invoice_number"].lower()})
        alternate = [self.upload(values, client=2), self.upload(values, year=1)]
        original_fields = Invoice.model_validate(values)
        self.assertEqual(self.issue_codes(later), {"DUPLICATE"})
        for document_id in alternate:
            with self.subTest(document_id=document_id):
                self.assertEqual(save_review(document_id, 0, original_fields, "approve"), [])
        self.assertEqual(save_review(original, 0, Invoice.model_validate(sample(2)), "save"), [])
        self.assertNotIn("DUPLICATE", self.issue_codes(later))
        current = self.review(later)
        revision = current["revision"] if current else 0
        self.assertEqual(save_review(later, revision, original_fields, "approve"), [])
        self.assertEqual(self.review(later)["status"], "approved")

    def test_only_one_concurrent_duplicate_can_be_approved(self):
        invoice = Invoice.model_validate(sample(1))
        first, second = self.upload(invoice.model_dump()), self.upload(invoice.model_dump())

        def approve(document_id):
            return save_review(document_id, 0, invoice, "approve")

        with ThreadPoolExecutor(max_workers=2) as workers:
            first_issues, second_issues = workers.map(approve, (first, second))
        self.assertEqual(first_issues, [])
        self.assertEqual({code for code, _ in second_issues}, {"DUPLICATE"})
        self.assertEqual(self.review(first)["status"], "approved")
        self.assertEqual(self.review(second)["status"], "review_needed")

    def test_manual_recovery_replaces_extraction_issues_and_saves_lines(self):
        document_id = self.upload(errors=[("SCHEMA", "Could not extract invoice number")])
        self.assertEqual(self.issue_codes(document_id), {"SCHEMA"})
        values = sample(1)
        self.assertEqual(save_review(document_id, 0, Invoice.model_validate(values), "save"), [])
        self.assertEqual(self.issue_codes(document_id), set())
        with connect() as db:
            item_rows = db.execute(
                """SELECT l.description FROM invoice_lines l
                   JOIN invoices i ON i.id=l.invoice_id WHERE i.document_id=? ORDER BY l.line_no""",
                (document_id,),
            )
            self.assertEqual([row["description"] for row in item_rows],
                             [line["description"] for line in values["lines"]])

    def test_review_missing_document(self):
        with self.assertRaises(KeyError):
            save_review(9999, 0, Invoice.model_validate(sample(1)), "save")


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("fastapi", "multipart")),
    "FastAPI and python-multipart are required",
)
class ReviewWebTests(unittest.TestCase):
    def test_preview_edit_approve_and_dashboard(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app
        from tests.test_staff_access import PASSWORD, csrf_token, sign_in

        with tempfile.TemporaryDirectory() as directory:
            options = {"GST_DB_PATH": str(Path(directory) / "review-web.sqlite3"),
                       "EXTRACTION_MODE": "sample"}
            with patch.dict(os.environ, options), TestClient(app) as client:
                upsert_staff("review-tests", PASSWORD, [1, 2])
                self.assertEqual(sign_in(client, "review-tests").status_code, 303)
                token = csrf_token(client.get("/"))
                payload = sample(1)
                source_file = Path(directory) / "invoice.pdf"
                write_text_pdf(source_file, invoice_rows(payload, "Review fixture"))
                source_bytes = source_file.read_bytes()
                document_id = persist(
                    1, 2, "invoice.pdf", source_bytes, "synthetic", "PDF text", "sample",
                    Invoice.model_validate({**payload, "grand_total": "1.00"}), [],
                )
                review_url = f"/invoices/{document_id}/review"
                page = client.get(review_url)
                self.assertEqual(page.status_code, 200)
                self.assertIn("GRAND_TOTAL", page.text)
                source_url = app.url_path_for("source_document", document_id=document_id)
                source = client.get(source_url)
                self.assertEqual(source.status_code, 200)
                self.assertTrue(source.headers["content-type"].startswith("application/pdf"))
                self.assertEqual(source.content, source_bytes)

                def submit(values, action, revision):
                    posted = [("revision", revision), ("action", action), ("csrf_token", token)]
                    posted.extend((key, value) for key, value in values.items() if key != "lines")
                    posted.extend((f"line_{key}", value) for line in values["lines"] for key, value in line.items())
                    return client.post(
                        review_url, content=urlencode(posted),
                        headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False,
                    )

                malformed = submit({**payload, "grand_total": "not-an-amount"}, "approve", "0")
                self.assertEqual(malformed.status_code, 422)
                with connect() as db:
                    current = db.execute("SELECT revision FROM document_review WHERE document_id=?",
                                         (document_id,)).fetchone()
                    self.assertEqual(current["revision"] if current else 0, 0)

                approved = submit(payload, "approve", "0")
                self.assertEqual(approved.status_code, 303)
                dashboard = client.get("/dashboard", params={"client_id": 1, "year_id": 2})
                self.assertEqual(dashboard.status_code, 200)
                self.assertIn(payload["invoice_number"], dashboard.text)
                self.assertIn("approved", dashboard.text.lower())

                scope = {"client_id": 1, "year_id": 2, "month": payload["invoice_date"][:7]}
                exported = client.get("/exports/csv", params=scope)
                self.assertEqual(exported.status_code, 200)
                self.assertIn(payload["invoice_number"], exported.text)
                tally = client.get("/exports/tally", params=scope)
                self.assertEqual(tally.status_code, 200)
                self.assertIn("Accounting Voucher View", tally.text)
                register = client.get("/exports/register", params=scope)
                self.assertEqual(register.status_code, 200)
                self.assertIn(payload["grand_total"], register.text)
                register_csv = client.get("/exports/register-csv", params=scope)
                self.assertEqual(register_csv.status_code, 200)
                self.assertIn(payload["grand_total"], register_csv.text)
                other_scope = {**scope, "client_id": 2}
                self.assertNotIn(payload["invoice_number"], client.get("/exports/csv", params=other_scope).text)
                self.assertEqual(client.get("/exports/csv", params={**scope, "month": "2026-13"}).status_code, 400)
