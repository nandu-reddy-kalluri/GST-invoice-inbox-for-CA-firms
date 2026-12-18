import copy
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx

from app.db import connect, initialize, persist
from app.schema import Invoice
from app.validation import checksum, validate
from scripts.generate_samples import generate, sample

HAS_PDF = "pypdf" in sys.modules or importlib.util.find_spec("pypdf") is not None
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart"))
HAS_OCR = bool(os.getenv("TESSERACT_CMD") or shutil.which("tesseract") or
               Path("C:/Program Files/Tesseract-OCR/tesseract.exe").is_file())
PROJECT = Path(__file__).resolve().parent.parent


class RuleTests(unittest.TestCase):
    def test_known_gstin_checksum(self):
        self.assertEqual(checksum("27AAPFU0939F1Z"), "V")

    def test_rule_codes(self):
        scenarios = [
            ("GSTIN_FORMAT", {"supplier_gstin": "wrong"}, {}),
            ("GSTIN_CHECKSUM", {"supplier_gstin": "27AAPFU0939F1Z0"}, {}),
            ("SUPPLIER_STATE_CODE", {"supplier_state": "00"}, {}),
            ("SUPPLIER_STATE_MISMATCH", {"supplier_state": "29"}, {}),
            ("POS_CODE", {"pos_code": "00"}, {}),
            ("POS_NAME", {"pos_name": "Karnataka"}, {}),
            ("LINE_QUANTITY", {}, {"quantity": "0"}),
            ("LINE_RATE", {}, {"tax_rate": "101"}),
            ("LINE_TAXABLE", {}, {"quantity": "11"}),
            ("LINE_TAX_SPLIT", {}, {"igst": "0.01"}),
            ("LINE_TAX_AMOUNT", {}, {"sgst": "1.00"}),
            ("LINE_TOTAL", {}, {"total": "1.00"}),
            ("MONEY_PRECISION", {}, {"total": "1.001"}),
            ("MONEY_PRECISION", {"grand_total": "1.001"}, {}),
            ("INVOICE_COMPONENT", {"taxable": "1.00"}, {}),
            ("INVOICE_TAX_SPLIT", {"igst": "1.00"}, {}),
            ("ROUNDING", {"rounding": "1.00"}, {}),
            ("GRAND_TOTAL", {"grand_total": "1.00"}, {}),
        ]
        for expected, header, line in scenarios:
            with self.subTest(rule=expected, header=header, line=line):
                data = sample(1)
                data.update(header)
                data["lines"][0].update(line)
                self.assertIn(expected, [code for code, _ in validate(Invoice.model_validate(data))])

    def test_clean_intra_inter_and_correct_rounding(self):
        a, b = sample(1), sample(2)
        a.update(rounding="0.10", grand_total="239.00")
        self.assertEqual(validate(Invoice.model_validate(a)), [])
        self.assertEqual(validate(Invoice.model_validate(b)), [])

    def test_strict_schema(self):
        malformed = [
            ("invoice_date", "2026-02-30"),
            ("taxable", 1.10),
            ("cgst", "NaN"),
            ("grand_total", "Infinity"),
            ("rounding", "--0.02"),
            ("invoice_number", "../ bad"),
            ("lines", []),
            ("unexpected", "value"),
        ]
        from pydantic import ValidationError
        for key, value in malformed:
            with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                Invoice.model_validate({**sample(1), key: value})
        missing = sample(1)
        missing.pop("supplier_gstin")
        with self.assertRaises(ValidationError):
            Invoice.model_validate(missing)


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(Path(directory.name) / "test.sqlite3"), "EXTRACTION_MODE": "sample"})
        env.start()
        self.addCleanup(env.stop)
        initialize()

    def save(self, payload, client=1, year=2):
        return persist(client, year, "example.pdf", b"sample", "original", "PDF text", "sample",
                       Invoice.model_validate(payload), [])

    def issues(self, document_id):
        with connect() as db:
            return [row["code"] for row in db.execute(
                "SELECT code FROM validation_results WHERE document_id=? ORDER BY id", (document_id,))]

    def test_duplicate_boundaries_and_audit(self):
        original = sample(1)
        variant = copy.deepcopy(original)
        variant["supplier_gstin"] = " " + original["supplier_gstin"].lower() + " "
        variant["invoice_number"] = original["invoice_number"].lower()
        for client, year, codes in [(1, 2, []), (2, 2, []), (1, 1, []), (1, 2, ["DUPLICATE"])]:
            with self.subTest(client=client, year=year, codes=codes):
                document_id = self.save(variant if codes else original, client, year)
                self.assertEqual(self.issues(document_id), codes)
        with connect() as db:
            for table, count in (("documents", 4), ("invoices", 4), ("invoice_lines", 4), ("audit_history", 8)):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)
            self.assertEqual(db.execute("SELECT extracted_text FROM documents WHERE id=1").fetchone()[0], "original")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE invoices SET client_id=2 WHERE id=1")

    def test_manifest_validation(self):
        path = PROJECT / "samples" / "manifest.json"
        if not path.exists():
            with tempfile.TemporaryDirectory() as directory:
                generate(Path(directory))
                records = json.loads((Path(directory) / "manifest.json").read_text(encoding="utf-8"))
        else:
            records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 150)
        failures = []
        for case in records:
            row = self.save(case["expected"], case["client_id"], case["year_id"])
            actual = Counter(self.issues(row))
            if actual != Counter(case["expected_errors"]):
                failures.append((case["pdf"], dict(actual), case["expected_errors"]))
        self.assertEqual(failures, [], f"Manifest mismatches: {failures}")


class ExtractionTests(unittest.TestCase):
    @unittest.skipUnless(HAS_PDF, "pypdf is required for document extraction")
    def test_text_invoice_split_across_two_pages(self):
        from io import BytesIO

        from pypdf import PdfWriter
        from app.extraction import read_document, sample_payload
        from scripts.generate_samples import invoice_rows, write_text_pdf

        invoice = sample(1)
        rows = invoice_rows(invoice, "CLEAN")
        with tempfile.TemporaryDirectory() as directory:
            pages = [Path(directory) / f"page-{i}.pdf" for i in (1, 2)]
            write_text_pdf(pages[0], rows[:9])
            write_text_pdf(pages[1], rows[9:])
            writer = PdfWriter()
            for page in pages:
                writer.append(page)
            stream = BytesIO()
            writer.write(stream)
        text, method = read_document(stream.getvalue(), ".pdf")
        self.assertEqual(method, "PDF text")
        self.assertEqual(Invoice.model_validate(sample_payload(text)).model_dump(), invoice)

    @unittest.skipUnless(HAS_PDF, "pypdf is required for document extraction")
    def test_manifest_pdf_fields(self):
        from app.extraction import read_document, structure

        directory = PROJECT / "samples"
        if not (directory / "manifest.json").exists():
            temporary = tempfile.TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            directory = Path(temporary.name)
            generate(directory)
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        failures = []
        with patch.dict(os.environ, {"EXTRACTION_MODE": "sample"}):
            for case in manifest:
                original, method = read_document((directory / case["pdf"]).read_bytes(), ".pdf")
                invoice, errors, _ = structure(original)
                if invoice is None or invoice.model_dump() != case["expected"] or method != "PDF text":
                    failures.append((case["pdf"], errors or (invoice.model_dump(), method)))
        self.assertEqual(failures, [], f"PDF mismatches: {failures}")

    def test_model_mocked_http_and_schema_failure(self):
        from app.extraction import structure

        request_bodies = []
        payload = sample(1)

        def provider(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-secret")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "mock-invoice")
            self.assertEqual(body["messages"][1]["content"], "synthetic invoice text")
            request_bodies.append(body)
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

        mocked = httpx.Client(transport=httpx.MockTransport(provider))
        options = {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://model.test/v1",
                   "LLM_MODEL": "mock-invoice", "LLM_API_KEY": "test-secret"}
        with patch.dict(os.environ, options), patch("app.extraction.httpx.Client", return_value=mocked):
            invoice, errors, mode = structure("synthetic invoice text")
        self.assertEqual((invoice.model_dump(), errors, mode), (payload, [], "model"))
        payload.pop("grand_total")
        with patch.dict(os.environ, options), patch("app.extraction.httpx.Client", return_value=httpx.Client(transport=httpx.MockTransport(provider))):
            invoice, errors, _ = structure("synthetic invoice text")
        self.assertIsNone(invoice)
        self.assertEqual(errors, [("SCHEMA", "grand_total: Field required")])
        self.assertEqual(len(request_bodies), 2)

    def test_unreadable_and_missing_ocr(self):
        from PIL import Image
        from app.extraction import ReadError, ocr, read_document

        if HAS_PDF:
            with self.assertRaisesRegex(ReadError, "Could not read"):
                read_document(b"broken", ".pdf")
        with self.assertRaisesRegex(ReadError, "Could not read"):
            read_document(b"broken", ".jpg")
        with patch.dict(os.environ, {"TESSERACT_CMD": "", "OCR_ENGINE": "tesseract"}), patch("app.extraction.shutil.which", return_value=None), \
             patch("app.extraction.Path.is_file", return_value=False):
            with self.assertRaisesRegex(ReadError, "OCR requires Tesseract"):
                ocr(Image.new("RGB", (20, 20)))


@unittest.skipUnless(HAS_PDF and HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app
        from tests.test_staff_access import PASSWORD, csrf_token, sign_in

        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.samples = PROJECT / "samples"
        if not (cls.samples / "manifest.json").is_file():
            cls.samples = Path(directory.name) / "samples"
            generate(cls.samples)
        options = patch.dict(os.environ, {"GST_DB_PATH": str(Path(directory.name) / "web.sqlite3"), "EXTRACTION_MODE": "sample"})
        options.start()
        cls.addClassCleanup(options.stop)
        context = TestClient(app)
        cls.client = context.__enter__()
        cls.addClassCleanup(context.__exit__, None, None, None)
        upsert_staff("inbox-tests", PASSWORD, [1, 2])
        login = sign_in(cls.client, "inbox-tests")
        if login.status_code != 303:
            raise AssertionError(f"Fixture login failed with status {login.status_code}")
        cls.upload_token = csrf_token(cls.client.get("/"))

    def upload(self, filename, client_id=1):
        return self.client.post(
            "/upload", data={"client_id": client_id, "year_id": 2, "csrf_token": self.upload_token},
            files={"file": (filename, (self.samples / filename).read_bytes())},
        )

    def test_text_upload_and_display(self):
        self.assertIn("Synthetic Client B", self.client.get("/").text)
        response = self.upload("001-clean.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 303)
        self.assertEqual(re.findall(r"<dd>(.*?)</dd>", response.text),
                         [str(value) for key, value in sample(1).items() if key != "lines"])
        self.assertIn("Validation passed", response.text)
        self.assertIn("PDF text", response.text)
        self.assertIn("DUPLICATE", self.upload("001-clean.pdf").text)
        self.assertIn("Validation passed", self.upload("001-clean.pdf", client_id=2).text)
        self.assertIn("GSTIN_CHECKSUM", self.upload("111-bad-checksum.pdf").text)

    @unittest.skipUnless(os.getenv("OCR_ENGINE") == "windows" and os.name == "nt", "Set OCR_ENGINE=windows for the Windows OCR integration test")
    def test_windows_ocr_preserves_source_and_sends_uncertain_values_to_review(self):
        for filename in ("002-clean-scan.pdf", "003-clean.jpg"):
            with self.subTest(filename=filename):
                response = self.upload(filename)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Windows OCR", response.text)
                self.assertIn("Original extracted text", response.text)
                self.assertIn("Supplier", response.text)
                review = self.client.get(str(response.url) + "/review")
                self.assertEqual(review.status_code, 200)
                self.assertIn('name="invoice_date" value="2026-04-', review.text)

    @unittest.skipUnless(HAS_OCR, "Tesseract executable is required")
    def test_scanned_pdf_and_photo_uploads(self):
        for filename, number in [("002-clean-scan.pdf", 2), ("003-clean.jpg", 3)]:
            with self.subTest(filename=filename), patch.dict(os.environ, {"OCR_ENGINE":"tesseract"}):
                response = self.upload(filename)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(re.findall(r"<dd>(.*?)</dd>", response.text),
                                 [str(value) for key, value in sample(number).items() if key != "lines"],
                                 response.text)
                self.assertIn("Tesseract OCR", response.text)
                self.assertIn("Validation passed", response.text)

