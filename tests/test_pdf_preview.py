import os
import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from fastapi.testclient import TestClient

from app.auth import upsert_staff
from app.db import connect, persist
from app.main import app


class PdfPreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(Path(folder.name) / "preview.sqlite3")})
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        upsert_staff("preview-user", "fixture-password-123", [1], role="viewer")
        writer = PdfWriter()
        writer.add_blank_page(width=600, height=800)
        writer.add_blank_page(width=600, height=800)
        output = BytesIO()
        writer.write(output)
        self.document = persist(1, 2, "two-pages.pdf", output.getvalue(), "PDF text",
                                "", "sample", None, [], actor="fixture")
        login = self.client.get("/login")
        token = re.search(r'name="csrf_token"\s+value="([^"]+)"', login.text).group(1)
        result = self.client.post("/login", data={"username": "preview-user",
                                 "password": "fixture-password-123", "csrf_token": token})
        self.assertEqual(result.status_code, 303)

    def test_preview_pages_and_bounds(self):
        from app.pdf_preview import page_count
        url = f"/invoices/{self.document}/preview"
        for page in (1, 2):
            response = self.client.get(f"{url}/{page}")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get(f"{url}/0").status_code, 404)
        self.assertEqual(self.client.get(f"{url}/3").status_code, 404)
        self.assertEqual(page_count(b"not a PDF"), 0)

    def test_preview_requires_client_access(self):
        with connect() as db:
            db.execute("UPDATE documents SET client_id=2 WHERE id=?", (self.document,))
        self.assertEqual(self.client.get(f"/invoices/{self.document}/preview/1").status_code, 404)
