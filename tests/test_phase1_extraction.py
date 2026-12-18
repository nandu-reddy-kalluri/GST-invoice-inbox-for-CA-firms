import importlib.util
import json
import os
import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
from PIL import Image

from app.db import connect, initialize
from app.extraction import extract_upload, structure_draft
from scripts.generate_samples import sample

PASSWORD = "fixture-staff-password"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def _csrf(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    assert match, f"Missing CSRF token in status {response.status_code}"
    return match.group(1)


class ExtractionDraftTests(unittest.TestCase):
    def test_explicit_zero_tax_preserved_and_missing_stays_nullable(self):
        explicit_zero = sample(1)
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.model_payload", return_value=explicit_zero):
                invoice, errors, mode, draft, uncertain = structure_draft("raw")
        self.assertEqual(mode, "model")
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.igst, "0.00")
        self.assertEqual(errors, [])
        self.assertIsNone(draft)
        self.assertEqual(uncertain, [])

        missing_tax = sample(1)
        missing_tax["cgst"] = None
        missing_tax["lines"][0]["cgst"] = None
        missing_tax["uncertain_fields"] = ["supplier_gstin"]
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.model_payload", return_value=missing_tax):
                invoice, errors, mode, draft, uncertain = structure_draft("raw")
        self.assertIsNone(invoice)
        self.assertIsNotNone(draft)
        self.assertEqual(draft["cgst"], "")
        self.assertEqual(draft["lines"][0]["cgst"], "")
        self.assertIn("cgst", uncertain)
        self.assertIn("supplier_gstin", uncertain)
        self.assertTrue(any(code == "MISSING_FIELD" for code, _ in errors))

    def test_malformed_model_output_and_timeout(self):
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.model_payload", side_effect=httpx.ReadTimeout("timed out")):
                invoice, errors, _, draft, _ = structure_draft("raw")
        self.assertIsNone(invoice)
        self.assertIsNone(draft)
        self.assertEqual(errors[0][0], "MODEL_TIMEOUT")

        bad_payload = {**sample(1), "taxable": 202.46}  # JSON number instead of decimal string
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.model_payload", return_value=bad_payload):
                invoice, errors, _, _, _ = structure_draft("raw")
        self.assertIsNone(invoice)
        self.assertEqual(errors[0][0], "SCHEMA")

    def test_retries_on_503_and_surfaces_http_status_when_exhausted(self):
        req = httpx.Request("POST", "http://mock/v1/chat/completions")
        ok_body = {"choices": [{"message": {"content": "```json\n" + json.dumps(sample(1)) + "\n```"}}]}
        responses = [
            httpx.Response(503, request=req),
            httpx.Response(503, request=req),
            httpx.Response(200, json=ok_body, request=req),
        ]
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.time.sleep") as mock_sleep, patch.object(httpx.Client, "post", side_effect=responses):
                invoice, errors, _, _, _ = structure_draft("raw")
        self.assertIsNotNone(invoice)
        self.assertEqual(errors, [])
        self.assertEqual(mock_sleep.call_count, 2)

        always_503 = [httpx.Response(503, request=req), httpx.Response(503, request=req), httpx.Response(503, request=req)]
        with patch.dict(os.environ, {"EXTRACTION_MODE": "model", "LLM_BASE_URL": "http://mock/v1", "LLM_MODEL": "m"}):
            with patch("app.extraction.time.sleep"), patch.object(httpx.Client, "post", side_effect=always_503):
                invoice, errors, _, _, _ = structure_draft("raw")
        self.assertIsNone(invoice)
        self.assertEqual(errors[0][0], "MODEL_RESPONSE")
        self.assertIn("HTTP 503", errors[0][1])

    def test_gemini_vision_mocked_and_timeout(self):
        from PIL import Image
        from io import BytesIO
        buf = BytesIO()
        Image.new("RGB", (40, 40), "white").save(buf, format="PNG")
        png_bytes = buf.getvalue()

        payload = sample(1)
        payload["uncertain_fields"] = ["rounding"]
        with patch.dict(os.environ, {"EXTRACTION_MODE": "gemini_vision", "GEMINI_API_KEY": "fake-key"}):
            with patch("app.extraction.gemini_vision_payload", return_value=payload):
                _, method, invoice, errors, mode, _, uncertain = extract_upload(png_bytes, ".png")
        self.assertEqual(method, "Gemini Vision")
        self.assertEqual(mode, "gemini_vision")
        self.assertIsNotNone(invoice)
        self.assertEqual(uncertain, ["rounding"])
        self.assertEqual([c for c, _ in errors], ["UNCERTAIN_FIELD"])

        with patch.dict(os.environ, {"EXTRACTION_MODE": "gemini_vision", "GEMINI_API_KEY": "fake-key"}):
            with patch("app.extraction.gemini_vision_payload", side_effect=httpx.ReadTimeout("slow")):
                _, method, invoice, errors, _, _, _ = extract_upload(png_bytes, ".png")
        self.assertEqual(method, "Gemini Vision")
        self.assertIsNone(invoice)
        self.assertEqual(errors[0][0], "MODEL_TIMEOUT")


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class ReviewUncertainDraftTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {
            "GST_DB_PATH": str(self.folder / "draft.sqlite3"),
            "EXTRACTION_MODE": "gemini_vision",
            "GEMINI_API_KEY": "fake-key",
        })
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        upsert_staff("staff-a", PASSWORD, [1])

    def test_review_shows_method_uncertain_fields_and_audits_fix(self):
        from PIL import Image
        from io import BytesIO
        buf = BytesIO()
        Image.new("RGB", (50, 50), "white").save(buf, format="PNG")

        login = self.client.get("/login")
        self.client.post("/login", data={"username": "staff-a", "password": PASSWORD, "csrf_token": _csrf(login)})
        home = self.client.get("/")

        draft_payload = sample(1)
        draft_payload["cgst"] = None
        with patch("app.extraction.gemini_vision_payload", return_value=draft_payload):
            upload = self.client.post(
                "/upload",
                data={"client_id": "1", "year_id": "2", "csrf_token": _csrf(home)},
                files={"file": ("scan.png", buf.getvalue(), "image/png")},
            )
        self.assertEqual(upload.status_code, 303)
        doc_id = int(upload.headers["location"].rsplit("/", 1)[-1])

        review = self.client.get(f"/invoices/{doc_id}/review")
        self.assertEqual(review.status_code, 200)
        self.assertIn("Gemini Vision", review.text)
        self.assertIn("cgst", review.text)
        self.assertIn("field-uncertain", review.text)

        # Staff supplies missing cgst and approves
        fixed = sample(1)
        fields = [("revision", "0"), ("action", "approve"), ("csrf_token", _csrf(review))]
        fields.extend((k, v) for k, v in fixed.items() if k != "lines")
        fields.extend((f"line_{k}", v) for line in fixed["lines"] for k, v in line.items())
        res = self.client.post(
            f"/invoices/{doc_id}/review",
            content=urlencode(fields),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(res.status_code, 303)
        with connect() as db:
            events = [row["event"] for row in db.execute(
                "SELECT event FROM audit_history WHERE document_id=? ORDER BY id", (doc_id,),
            )]
        self.assertIn("approved", events)

class ExtractionProviderRegressionTests(unittest.TestCase):
    def test_invalid_timeout_is_reported_as_configuration(self):
        from app.extraction import structure_draft

        for value in ("nan", "inf", "zero", "0", "-1"):
            with self.subTest(value=value), patch.dict(os.environ, {
                "EXTRACTION_MODE": "model", "LLM_TIMEOUT_SECONDS": value,
            }), patch("app.extraction.httpx.Client") as client:
                invoice, errors, _, _, _ = structure_draft("fixture invoice")
                self.assertIsNone(invoice)
                self.assertEqual(errors[0][0], "MODEL_CONFIG")
                client.assert_not_called()

    def test_gemini_uses_answer_parts_and_rejects_incomplete_output(self):
        import httpx
        from app.extraction import gemini_vision_payload

        parts = [{"text": "Thinking about the document", "thought": True},
                 {"text": '{"invoice_number":'}, {"text": '"TEST-1"}'}]
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}):
            for finish_reason in ("STOP", "MAX_TOKENS"):
                candidate = {"finishReason": finish_reason, "content": {"parts": parts}}
                transport = httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"candidates": [candidate]})
                )
                with self.subTest(finish_reason=finish_reason), httpx.Client(transport=transport) as client:
                    if finish_reason == "STOP":
                        self.assertEqual(gemini_vision_payload(b"fixture", "image/png", client),
                                         {"invoice_number": "TEST-1"})
                    else:
                        with self.assertRaisesRegex(ValueError, "did not finish"):
                            gemini_vision_payload(b"fixture", "image/png", client)

    def test_truncated_image_is_not_sent_for_vision_extraction(self):
        output = BytesIO()
        Image.new("RGB", (64, 64), "white").save(output, "JPEG")
        with patch.dict(os.environ, {"EXTRACTION_MODE": "gemini_vision"}):
            with patch("app.extraction.gemini_vision_payload") as provider:
                _, method, invoice, errors, _, _, _ = extract_upload(output.getvalue()[:-16], ".jpg")
            self.assertEqual(method, "Read failed")
            self.assertIsNone(invoice)
            self.assertEqual(errors[0][0], "DOCUMENT_READ")
            provider.assert_not_called()

    def test_rapidocr_engine_selection_and_row_reconstruction(self):
        from app.extraction import ocr_command
        from app.rapid_ocr import _reconstruct_lines, available

        if not available():
            self.skipTest("rapidocr-onnxruntime not installed")
        with patch.dict(os.environ, {"OCR_ENGINE": "rapidocr"}):
            self.assertEqual(ocr_command(), ("RapidOCR", "rapidocr"))
        boxes = [
            ([[100, 50], [200, 50], [200, 70], [100, 70]], "Office Paper | 2 |", 0.96),
            ([[210, 52], [320, 52], [320, 72], [210, 72]], "101.23 | 18", 0.95),
            ([[10, 10], [150, 10], [150, 30], [10, 30]], "Invoice Number: INV-0001", 0.99),
        ]
        self.assertEqual(_reconstruct_lines(boxes), "Invoice Number: INV-0001\nOffice Paper | 2 | 101.23 | 18")

    def test_sample_mode_preserves_partial_draft_when_one_field_fails_schema(self):
        from app.extraction import structure, structure_draft

        text = "\n".join([
            "Invoice Number: INV-0014", "Invoice Date: 2026-04-14",
            "Supplier GSTIN: 27FICPN0123Q1Z1", "Supplier State Code: 27",
            "Place of Supply Code: 29", "Place of Supply Name: Karnataka",
            "Taxable Value: 571.15", "CGST: 0.00", "SGST: 0.00", "IGST: 102.81",
            "Rounding: o.00", "Grand Total: 673.96",
            "Line 1: Office Paper | 5 | 114.23 | 18 | 571.15 | 0.00 | 0.00 | 102.81 | 673.96",
        ])
        with patch.dict(os.environ, {"EXTRACTION_MODE": "sample"}):
            strict_inv, strict_errs, _ = structure(text)
            self.assertIsNone(strict_inv)
            self.assertEqual(strict_errs[0][0], "SCHEMA")
            inv, errs, _, draft_data, uncertain = structure_draft(text)
        self.assertIsNone(inv)
        self.assertIn("rounding", uncertain)
        self.assertIsNotNone(draft_data)
        self.assertEqual(draft_data["taxable"], "571.15")
        self.assertEqual(draft_data["rounding"], "")
        self.assertTrue(any(code == "MISSING_FIELD" and "rounding" in msg for code, msg in errs))

    def test_ambiguous_gstin_in_003_clean_jpg_routes_to_review_without_silent_rewrite(self):
        from pathlib import Path
        from app.extraction import extract_upload, ocr_command

        try:
            method, _ = ocr_command()
        except Exception:
            self.skipTest("OCR engine unavailable")
        if method != "Tesseract OCR":
            self.skipTest("Tesseract OCR not active")
        data = Path("samples/003-clean.jpg").read_bytes()
        with patch.dict(os.environ, {"EXTRACTION_MODE": "sample", "OCR_ENGINE": "tesseract"}):
            _, used_method, inv, errs, _, draft_data, uncertain = extract_upload(data, ".jpg")
        self.assertEqual(used_method, "Tesseract OCR")
        self.assertIsNone(inv)
        self.assertIsNotNone(draft_data)
        self.assertEqual(draft_data["invoice_number"], "INV-0003")
        self.assertEqual(draft_data["supplier_gstin"], "27FICPNo0123Q1Z1")
        self.assertTrue(any(code == "MISSING_FIELD" for code, _ in errs))
        self.assertTrue(any("sgst" in item for item in uncertain))

