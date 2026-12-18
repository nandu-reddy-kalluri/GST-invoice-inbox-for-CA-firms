import importlib.util
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.db import connect, initialize, persist
from app.review import save_review
from app.schema import Invoice
from scripts.generate_samples import sample

PASSWORD = "fixture-staff-password"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def _csrf(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    assert match
    return match.group(1)


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class AdminTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(self.folder / "admin.sqlite3"), "EXTRACTION_MODE": "sample"})
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        upsert_staff("admin-user", PASSWORD, [1, 2], is_admin=True)
        upsert_staff("staff-user", PASSWORD, [1], is_admin=False)

    def test_staff_update_rolls_back_if_audit_cannot_be_written(self):
        from app.auth import upsert_staff

        with connect() as db:
            original = db.execute(
                "SELECT id, password_hash FROM staff_accounts WHERE username='staff-user'"
            ).fetchone()
        with patch("app.auth.write_admin_audit", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                upsert_staff(
                    "staff-user", "replacement-test-password", [2],
                    replace=True, is_admin=True, actor="admin-user",
                )
        with connect() as db:
            account = db.execute(
                "SELECT password_hash, is_admin FROM staff_accounts WHERE id=?", (original["id"],)
            ).fetchone()
            clients = [row["client_id"] for row in db.execute(
                "SELECT client_id FROM staff_client_access WHERE staff_id=?", (original["id"],)
            )]
        self.assertEqual(account["password_hash"], original["password_hash"])
        self.assertFalse(account["is_admin"])
        self.assertEqual(clients, [1])

    def test_ordinary_staff_cannot_access_admin_routes(self):
        login = self.client.get("/login")
        self.client.post("/login", data={"username": "staff-user", "password": PASSWORD, "csrf_token": _csrf(login)})
        self.assertEqual(self.client.get("/admin").status_code, 403)
        home = self.client.get("/")
        token = _csrf(home)
        self.assertEqual(self.client.post("/admin/years", data={"label": "2027-28", "csrf_token": token}).status_code, 403)
        self.assertEqual(self.client.post("/admin/clients", data={"name": "X", "csrf_token": token}).status_code, 403)
        self.assertEqual(self.client.post("/admin/staff", data={"username": "u", "csrf_token": token}).status_code, 403)

    def test_bad_client_id_and_last_admin_change_are_rejected(self):
        login = self.client.get("/login")
        self.client.post("/login", data={"username": "admin-user", "password": PASSWORD, "csrf_token": _csrf(login)})
        token = _csrf(self.client.get("/admin"))
        response = self.client.post("/admin/clients", data={"client_id": "bad", "name": "X", "csrf_token": token})
        self.assertEqual(response.status_code, 422)
        response = self.client.post("/admin/staff", data={
            "username": "admin-user", "client_ids": ["1"], "is_admin": "0", "csrf_token": token,
            "staff_action": "update",
        })
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_staff_form_separates_creation_from_updates(self):
        login = self.client.get("/login")
        self.client.post("/login", data={"username": "admin-user", "password": PASSWORD, "csrf_token": _csrf(login)})
        token = _csrf(self.client.get("/admin"))
        fields = {"username": "staff-user", "password": PASSWORD, "is_admin": "1",
                  "client_ids": ["2"], "csrf_token": token}
        response = self.client.post("/admin/staff", data={**fields, "staff_action": "create"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("already exists", response.text)
        response = self.client.post("/admin/staff", data={**fields, "username": "new-user", "staff_action": "update"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("no longer exists", response.text)
        response = self.client.post("/admin/staff", data={**fields, "username": "new-user", "staff_action": "create"})
        self.assertEqual(response.status_code, 303)
        with connect() as db:
            roles = dict(db.execute("SELECT username, is_admin FROM staff_accounts"))
            self.assertEqual(roles["staff-user"], 0)
            self.assertEqual(roles["new-user"], 1)

    def test_admin_manages_clients_tally_ledgers_years_staff_and_audits(self):
        login = self.client.get("/login")
        self.client.post("/login", data={"username": "admin-user", "password": PASSWORD, "csrf_token": _csrf(login)})
        admin = self.client.get("/admin")
        self.assertEqual(admin.status_code, 200)
        token = _csrf(admin)

        # Update Client 1 Tally ledgers
        res = self.client.post("/admin/clients", data={
            "client_id": "1",
            "name": "Synthetic Client A",
            "gstin": "27AABCS1429B1ZU",
            "purchase_ledger": "GST Purchases A",
            "cgst_ledger": "CGST Input A",
            "sgst_ledger": "SGST Input A",
            "igst_ledger": "IGST Input A",
            "rounding_ledger": "Rounding A",
            "suppliers_json": '{"27FICPN0123Q1Z1": "Paper Co"}',
            "csrf_token": token,
        })
        self.assertEqual(res.status_code, 303)

        # Add financial year
        res_y = self.client.post("/admin/years", data={"label": "2027–28", "csrf_token": token})
        self.assertEqual(res_y.status_code, 303)

        # Update staff-user to have access to client 2 as well
        res_s = self.client.post("/admin/staff", data={
            "username": "staff-user", "password": "", "is_admin": "0", "staff_action": "update",
            "client_ids": ["1", "2"], "csrf_token": token,
        })
        self.assertEqual(res_s.status_code, 303)

        # Verify Tally export uses Client 1's configured ledgers
        inv = Invoice.model_validate(sample(1))
        doc_id = persist(1, 2, "001.pdf", b"%PDF-1.4", "text", "PDF text", "sample", inv, [], actor="admin-user")
        save_review(doc_id, 0, inv, "approve", actor="admin-user")
        tally = self.client.get("/exports/tally?client_id=1&year_id=2")
        self.assertEqual(tally.status_code, 200)
        self.assertIn("GST Purchases A", tally.text)
        self.assertIn("Paper Co", tally.text)

        with connect() as db:
            events = [row["event"] for row in db.execute("SELECT event FROM admin_audit_history ORDER BY id")]
        self.assertEqual(events, ["login_succeeded", "client_updated", "year_added", "staff_saved"])

    def test_health_endpoint_works_without_login(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok", "database": "ready"})
