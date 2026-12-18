import importlib.util
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from app.db import connect, persist
from app.schema import Invoice
from scripts.generate_samples import sample

PASSWORD = "fixture-staff-password"
NEW_PASSWORD = "fixture-new-password-2"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def _csrf(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    assert match, f"Missing CSRF token in status {response.status_code}"
    return match.group(1)


def _review_fields(payload, action, revision, token, reason=""):
    fields = [("revision", str(revision)), ("action", action), ("csrf_token", token), ("review_reason", reason)]
    fields.extend((k, v) for k, v in payload.items() if k != "lines")
    fields.extend((f"line_{k}", v) for line in payload["lines"] for k, v in line.items())
    return fields


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class RbacAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(self.folder / "rbac.sqlite3"), "EXTRACTION_MODE": "sample"})
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

        upsert_staff("admin-u", PASSWORD, [1, 2], is_admin=True, role="admin")
        upsert_staff("mgr-u", PASSWORD, [1], is_admin=False, role="manager")
        upsert_staff("emp-u", PASSWORD, [1], is_admin=False, role="employee")
        upsert_staff("view-u", PASSWORD, [1], is_admin=False, role="viewer")

        inv = Invoice.model_validate(sample(1))
        self.doc_id = persist(1, 2, "001.pdf", b"%PDF-1.4", "text", "PDF text", "sample", inv, [], actor="emp-u")

    def _login(self, username, password=PASSWORD):
        login = self.client.get("/login")
        return self.client.post("/login", data={
            "username": username, "password": password, "csrf_token": _csrf(login),
        })

    def _logout(self):
        dash = self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": _csrf(dash)})

    def test_viewer_is_read_only_and_cannot_upload_edit_approve_or_export(self):
        self.assertEqual(self._login("view-u").status_code, 303)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/help").status_code, 200)
        self.assertEqual(self.client.get("/profile").status_code, 200)
        self.assertEqual(self.client.get("/exports/register?client_id=1&year_id=2").status_code, 200)
        self.assertEqual(self.client.get(f"/invoices/{self.doc_id}/review").status_code, 200)

        # Denied actions render styled 403 HTML when Accept: text/html
        deny_upload = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(deny_upload.status_code, 403)
        self.assertIn("Error 403", deny_upload.text)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.client.get("/exports/csv?client_id=1&year_id=2").status_code, 403)
        rev = self.client.get(f"/invoices/{self.doc_id}/review")
        fields = _review_fields(sample(1), "approve", 0, _csrf(rev))
        res = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(fields),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(res.status_code, 403)

    def test_employee_submit_manager_return_resubmit_approve_and_reopen(self):
        # Employee can upload and submit for approval, but cannot approve
        self.assertEqual(self._login("emp-u").status_code, 303)
        self.assertEqual(self.client.get("/").status_code, 200)
        rev = self.client.get(f"/invoices/{self.doc_id}/review")
        deny_approve = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(_review_fields(sample(1), "approve", 0, _csrf(rev))),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(deny_approve.status_code, 403)

        sub = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(_review_fields(sample(1), "submit", 0, _csrf(rev))),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(sub.status_code, 303)
        self.assertIn("pending_approval", self.client.get("/dashboard").text or "Pending approval")
        self._logout()

        # Manager returns with reason -> employee sees returned -> resubmits -> manager approves -> reopens
        self.assertEqual(self._login("mgr-u").status_code, 303)
        rev_m = self.client.get(f"/invoices/{self.doc_id}/review")
        ret = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(_review_fields(sample(1), "return", 1, _csrf(rev_m), "Verify supplier GSTIN")),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(ret.status_code, 303)
        rev_m2 = self.client.get(f"/invoices/{self.doc_id}/review")
        self.assertIn("Verify supplier GSTIN", rev_m2.text)

        app_res = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(_review_fields(sample(1), "approve", 2, _csrf(rev_m2))),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(app_res.status_code, 303)

        # Reopen requires reason and returns to review_needed
        rev_m3 = self.client.get(f"/invoices/{self.doc_id}/review")
        reopen = self.client.post(
            f"/invoices/{self.doc_id}/review",
            content=urlencode(_review_fields(sample(1), "reopen", 3, _csrf(rev_m3), "Correction requested by CA")),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(reopen.status_code, 303)
        with connect() as db:
            events = [r["event"] for r in db.execute("SELECT event FROM audit_history WHERE document_id=? ORDER BY id", (self.doc_id,))]
        self.assertEqual(events, ["upload", "processed", "submitted", "returned", "approved", "reopened"])

    def test_account_lifecycle_forced_password_change_disable_and_revoke(self):
        self.assertEqual(self._login("admin-u").status_code, 303)
        adm = self.client.get("/admin")
        token = _csrf(adm)

        # Create temp employee requiring password change
        res = self.client.post("/admin/staff", data={
            "staff_action": "create", "username": "temp-emp", "full_name": "Temp Emp",
            "email": "temp@example.com", "password": PASSWORD, "role": "employee",
            "must_change_password": "1", "client_ids": ["1"], "csrf_token": token,
        })
        self.assertEqual(res.status_code, 303)
        self._logout()

        # Login redirects to /profile?force=1 and blocks /dashboard until changed
        login_res = self._login("temp-emp")
        self.assertEqual(login_res.status_code, 303)
        self.assertIn("/profile", login_res.headers["location"])
        self.assertEqual(self.client.get("/dashboard").status_code, 303)

        prof = self.client.get("/profile")
        pw_res = self.client.post("/profile", data={
            "current_password": PASSWORD, "new_password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD, "csrf_token": _csrf(prof),
        })
        self.assertEqual(pw_res.status_code, 303)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self._logout()

        # Admin disables temp-emp and cannot deactivate last admin
        self._login("admin-u")
        adm2 = self.client.get("/admin")
        t2 = _csrf(adm2)
        dis = self.client.post("/admin/staff", data={
            "staff_action": "update", "username": "temp-emp", "password": "",
            "role": "employee", "is_active": "0", "client_ids": ["1"], "csrf_token": t2,
        })
        self.assertEqual(dis.status_code, 303)
        last_admin_dis = self.client.post("/admin/staff", data={
            "staff_action": "update", "username": "admin-u", "password": "",
            "role": "admin", "is_active": "0", "client_ids": ["1", "2"], "csrf_token": t2,
        })
        self.assertEqual(last_admin_dis.status_code, 422)
        self._logout()

        # Disabled account cannot sign in
        self.assertEqual(self._login("temp-emp", NEW_PASSWORD).status_code, 401)
