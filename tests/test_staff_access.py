import importlib.util
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from app.db import connect, initialize, persist
from app.schema import Invoice
from scripts.generate_samples import invoice_rows, sample, write_text_pdf

PASSWORD = "fixture-staff-password"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def csrf_token(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    if not match:
        raise AssertionError(f"Missing CSRF field in response with status {response.status_code}")
    return match.group(1)


def sign_in(client, username, password=PASSWORD):
    login = client.get("/login")
    return client.post("/login", data={
        "username": username, "password": password, "csrf_token": csrf_token(login),
    }, follow_redirects=False)


def review_fields(payload, action, revision, token=None):
    fields = [("revision", revision), ("action", action)]
    if token is not None:
        fields.append(("csrf_token", token))
    fields.extend((field, value) for field, value in payload.items() if field != "lines")
    fields.extend((f"line_{field}", value) for line in payload["lines"] for field, value in line.items())
    return fields


class StaffAuditMigrationTests(unittest.TestCase):
    def test_existing_audit_rows_survive_actor_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "day3.sqlite3")
            with patch.dict(os.environ, {"GST_DB_PATH": database}):
                initialize()
                document_id = persist(
                    1, 2, "legacy.pdf", b"%PDF-source", "original", "PDF text",
                    "sample", Invoice.model_validate(sample(1)), [],
                )
                with connect() as db:
                    db.execute("ALTER TABLE audit_history DROP COLUMN actor")
                    previous = [tuple(row) for row in db.execute(
                        "SELECT id,event,details,created_at FROM audit_history WHERE document_id=? ORDER BY id",
                        (document_id,),
                    )]
                initialize()
                initialize()
                with connect() as db:
                    migrated = [tuple(row) for row in db.execute(
                        "SELECT id,event,details,created_at,actor FROM audit_history WHERE document_id=? ORDER BY id",
                        (document_id,),
                    )]
                self.assertEqual(migrated, [(*row, "legacy") for row in previous])


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class StaffAccessTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {
            "GST_DB_PATH": str(self.folder / "staff.sqlite3"), "EXTRACTION_MODE": "sample",
        })
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        upsert_staff("staff-a", PASSWORD, [1])
        upsert_staff("staff-b", PASSWORD, [2])

    def pdf(self, payload, name):
        target = self.folder / name
        write_text_pdf(target, invoice_rows(payload, "Access fixture"))
        return target.read_bytes()

    def seed(self, number, client_id):
        payload = sample(number)
        filename = f"client-{client_id}-invoice.pdf"
        document_id = persist(
            client_id, 2, filename, self.pdf(payload, filename), "original", "PDF text",
            "sample", Invoice.model_validate(payload), [],
        )
        return document_id

    def upload(self, payload, client_id, token=None):
        filename = "upload-fixture.pdf"
        fields = {"client_id": client_id, "year_id": 2}
        if token is not None:
            fields["csrf_token"] = token
        return self.client.post(
            "/upload", files={"file": (filename, self.pdf(payload, filename), "application/pdf")}, data=fields,
        )

    def submit_review(self, document_id, payload, token=None, action="save", revision="0"):
        fields = review_fields(payload, action, revision, token)
        return self.client.post(
            f"/invoices/{document_id}/review", content=urlencode(fields),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    def test_login_form_survives_opening_another_tab_and_local_port(self):
        demo_url = "http://localhost:8001"
        first_token = csrf_token(self.client.get(f"{demo_url}/login"))
        self.assertEqual(first_token, csrf_token(self.client.get(f"{demo_url}/login")))
        self.assertNotEqual(first_token, csrf_token(self.client.get("http://localhost:8000/login")))
        result = self.client.post(f"{demo_url}/login", data={
            "username": "staff-a", "password": PASSWORD, "csrf_token": first_token,
        })
        self.assertEqual(result.status_code, 303)
        self.assertEqual(self.client.get(f"{demo_url}/dashboard").status_code, 200)
        self.assertEqual(self.client.get("http://localhost:8000/dashboard").status_code, 303)

    def test_staff_login_and_logout_control_access(self):
        response = self.client.get("/dashboard")
        self.assertIn(response.status_code, (302, 303, 307))
        self.assertIn("/login", response.headers["location"])

        wrong = sign_in(self.client, "staff-a", "invalid-test-password")
        self.assertIn(wrong.status_code, (400, 401, 403))
        self.assertIn(self.client.get("/dashboard").status_code, (302, 303, 307))

        self.assertIn(sign_in(self.client, "staff-a").status_code, (302, 303))
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        logout = self.client.post("/logout", data={"csrf_token": csrf_token(response)})
        self.assertIn(logout.status_code, (302, 303))
        self.assertIn(self.client.get("/dashboard").status_code, (302, 303, 307))

    def test_assigned_client_limits_dashboard_previews_edits_uploads_and_exports(self):
        visible = self.seed(1, 1)
        restricted = self.seed(2, 2)
        self.assertIn(sign_in(self.client, "staff-a").status_code, (302, 303))
        upload = self.client.get("/")
        token = csrf_token(upload)
        self.assertIn("Synthetic Client A", upload.text)
        self.assertNotIn("Synthetic Client B", upload.text)
        self.assertEqual(self.client.get(f"/invoices/{visible}/source").status_code, 200)
        dashboard = self.client.get("/dashboard", params={"client_id": 1, "year_id": 2})
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(sample(1)["invoice_number"], dashboard.text)
        self.assertNotIn(sample(2)["invoice_number"], dashboard.text)

        for path in (f"/invoices/{restricted}", f"/invoices/{restricted}/review",
                     f"/invoices/{restricted}/source"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        restricted_scope = {"client_id": 2, "year_id": 2}
        for path in ("/dashboard", "/exports/csv", "/exports/tally",
                     "/exports/register", "/exports/register-csv"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, params=restricted_scope).status_code, 404)
        self.assertEqual(self.submit_review(restricted, sample(2), token).status_code, 404)
        self.assertEqual(self.upload(sample(3), 2, token).status_code, 404)

        with connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)
            self.assertIsNone(db.execute(
                "SELECT revision FROM document_review WHERE document_id=?", (restricted,),
            ).fetchone())

    def test_batch_keeps_valid_files_and_reports_invalid_ones(self):
        self.assertEqual(sign_in(self.client, "staff-a").status_code, 303)
        token = csrf_token(self.client.get("/"))
        files = [
            ("files", ("invoice-a.pdf", self.pdf(sample(1), "invoice-a.pdf"), "application/pdf")),
            ("files", ("wrong-format.pdf", b"plain text", "application/pdf")),
            ("files", ("invoice-b.pdf", self.pdf(sample(2), "invoice-b.pdf"), "application/pdf")),
        ]
        data = {"csrf_token": token, "client_id": 1, "year_id": 2}
        response = self.client.post("/upload/batch", data=data, files=files)
        self.assertEqual(response.status_code, 200)
        for filename, _, _ in (file for _, file in files):
            self.assertIn(filename, response.text)
        self.assertIn("file contents do not match", response.text)
        self.assertEqual(self.client.post("/upload/batch", data={**data, "client_id": 2}, files=files).status_code, 404)
        self.assertEqual(self.client.post("/upload/batch", data=data, files=files * 2).status_code, 400)
        with connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)

    def test_upload_and_review_require_form_token_and_attribute_audit_to_staff(self):
        self.assertIn(sign_in(self.client, "staff-a").status_code, (302, 303))
        token = csrf_token(self.client.get("/"))
        invoice = sample(1)
        self.assertEqual(self.upload(invoice, 1).status_code, 403)
        response = self.upload({**invoice, "grand_total": "1.00"}, 1, token)
        self.assertEqual(response.status_code, 303)
        document_id = int(response.headers["location"].rsplit("/", 1)[-1])

        self.assertEqual(self.submit_review(document_id, invoice).status_code, 403)
        self.assertEqual(self.submit_review(document_id, invoice, token).status_code, 303)

        self.assertEqual(self.client.post("/logout", data={"csrf_token": token}).status_code, 303)
        self.assertIn(sign_in(self.client, "staff-b").status_code, (302, 303))
        other_token = csrf_token(self.client.get("/"))
        self.assertEqual(
            self.submit_review(document_id, invoice, other_token, "approve", "1").status_code, 404,
        )

        self.assertEqual(self.client.post("/logout", data={"csrf_token": other_token}).status_code, 303)
        self.assertIn(sign_in(self.client, "staff-a").status_code, (302, 303))
        token = csrf_token(self.client.get("/"))
        self.assertEqual(self.submit_review(document_id, invoice, token, "approve", "1").status_code, 303)
        with connect() as db:
            history = db.execute(
                "SELECT event,actor,details FROM audit_history WHERE document_id=? ORDER BY id", (document_id,),
            ).fetchall()
        self.assertEqual([row["event"] for row in history], ["upload", "processed", "review_saved", "approved"])
        self.assertEqual({row["actor"] for row in history}, {"staff-a"})
        self.assertEqual(json.loads(history[2]["details"])["changes"]["grand_total"],
                         {"before": "1.00", "after": invoice["grand_total"]})
