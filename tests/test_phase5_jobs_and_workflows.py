import importlib.util
import json
import os
import re
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.db import connect, persist
from app.review import ReviewConflict, save_review
from app.schema import Invoice
from scripts.generate_samples import sample, write_text_pdf

PASSWORD = "fixture-staff-password"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def _csrf(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    assert match, f"Missing CSRF token in status {response.status_code}"
    return match.group(1)


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class BackgroundJobsAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(self.folder / "jobs.sqlite3"), "EXTRACTION_MODE": "sample"})
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

        upsert_staff("admin-u", PASSWORD, [1, 2], is_admin=True, role="admin")
        upsert_staff("staff-b", PASSWORD, [2], is_admin=False, role="manager")

    def _login(self, username):
        login = self.client.get("/login")
        return self.client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": _csrf(login)})

    def test_async_batch_job_progress_dedup_and_isolation(self):
        pdf1 = self.folder / "001.pdf"
        write_text_pdf(pdf1, sample(1))
        raw = pdf1.read_bytes()

        self._login("admin-u")
        home = self.client.get("/")
        files = [
            ("files", ("001.pdf", raw, "application/pdf")),
            ("files", ("001-copy.pdf", raw, "application/pdf")),  # duplicate hash in same batch
            ("files", ("bad.txt", b"not-pdf", "text/plain")),     # unsupported file
        ]
        res = self.client.post(
            "/upload/batch/async",
            data={"client_id": "1", "year_id": "2", "csrf_token": _csrf(home)},
            files=files,
        )
        self.assertEqual(res.status_code, 303)
        job_url = res.headers["location"].replace("http://testserver", "")
        job_id = int(job_url.rsplit("/", 1)[-1])

        # Poll until background thread completes
        for _ in range(40):
            status_res = self.client.get(f"/jobs/{job_id}/status")
            self.assertEqual(status_res.status_code, 200)
            data = status_res.json()
            if data["job"]["status"] in ("completed", "completed_with_errors"):
                break
            time.sleep(0.05)

        self.assertEqual(data["job"]["status"], "completed_with_errors")
        self.assertEqual(data["job"]["completed_files"], 1)
        self.assertEqual(data["job"]["failed_files"], 2)
        self.assertIn("Duplicate file skipped", data["items"][1]["error_message"])
        self.assertEqual(self.client.get(job_url).status_code, 200)

        # Cross-client isolation: staff-b (client 2 only) cannot view client 1's job
        dash = self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": _csrf(dash)})
        self._login("staff-b")
        self.assertEqual(self.client.get(job_url).status_code, 404)
        self.assertEqual(self.client.get(f"/jobs/{job_id}/status").status_code, 404)

    def test_reconciliation_mismatch_explanation_resolution_supplier_analytics_and_audit_search(self):
        inv2 = Invoice.model_validate(sample(2))
        doc_id = persist(1, 2, "002.pdf", b"%PDF-1.4", "text", "PDF text", "sample", inv2, [], actor="admin-u")
        save_review(doc_id, 0, inv2, "approve", actor="admin-u")

        payload = json.dumps({
            "data": {
                "gstin": "27AABCS1429B1ZU",
                "rtnprd": "042026",
                "docdata": {
                    "b2b": [{
                        "ctin": "27FICPN0123Q1Z1",
                        "inv": [{
                            "inum": "INV-0002", "dt": "02-04-2026", "typ": "R",
                            "items": [{"txval": 306.69, "cgst": 0, "sgst": 0, "igst": 54.20}],
                        }],
                    }],
                },
            },
        }).encode("utf-8")

        self._login("admin-u")
        rec = self.client.get("/reconcile")
        imp = self.client.post(
            "/reconcile",
            data={"client_id": "1", "year_id": "2", "statement_period": "2026-04", "csrf_token": _csrf(rec)},
            files={"file": ("2b.json", payload, "application/json")},
        )
        run_id = int(imp.headers["location"].split("run_id=")[-1])
        detail = self.client.get(f"/reconcile?run_id={run_id}")
        self.assertIn("IGST differs (+1.00: Books 55.20 vs 2B 54.20)", detail.text)

        with connect() as db:
            item_id = db.execute("SELECT id FROM reconciliation_items WHERE run_id=?", (run_id,)).fetchone()["id"]
        res_post = self.client.post(
            f"/reconcile/{run_id}/items/{item_id}/resolve",
            data={"resolution_status": "accepted", "resolution_note": "Supplier credit note pending", "csrf_token": _csrf(detail)},
        )
        self.assertEqual(res_post.status_code, 303)
        detail2 = self.client.get(f"/reconcile?run_id={run_id}")
        self.assertIn("Supplier credit note pending", detail2.text)

        # Supplier analytics on purchase register
        reg = self.client.get("/exports/register?client_id=1&year_id=2")
        self.assertEqual(reg.status_code, 200)
        self.assertIn("Supplier analytics", reg.text)
        self.assertIn("27FICPN0123Q1Z1", reg.text)

        # Searchable admin audit log
        audit_search = self.client.get("/admin?audit_q=reconciliation_resolved")
        self.assertEqual(audit_search.status_code, 200)
        self.assertIn("reconciliation_resolved", audit_search.text)

    def test_concurrent_approvals_allow_only_one_winner(self):
        inv = Invoice.model_validate(sample(1))
        doc_id = persist(1, 2, "001.pdf", b"%PDF-1.4", "text", "PDF text", "sample", inv, [], actor="admin-u")

        def attempt():
            try:
                save_review(doc_id, 0, inv, "approve", actor="admin-u")
                return "approved"
            except ReviewConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(results), ["approved", "conflict"])

    def test_failed_login_audit_session_revocation_and_idle_timeout(self):
        # Failed login writes audit without password
        bad = self.client.post("/login", data={
            "username": "staff-b", "password": "wrong-password-123", "csrf_token": _csrf(self.client.get("/login")),
        })
        self.assertEqual(bad.status_code, 401)
        with connect() as db:
            row = db.execute("SELECT event, details FROM admin_audit_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["event"], "login_failed")
        self.assertNotIn("wrong-password-123", row["details"])

        # Admin revokes staff-b session -> staff-b immediately loses access
        from fastapi.testclient import TestClient
        from app.main import app
        with TestClient(app, follow_redirects=False) as client_b:
            lb = client_b.get("/login")
            client_b.post("/login", data={"username": "staff-b", "password": PASSWORD, "csrf_token": _csrf(lb)})
            self.assertEqual(client_b.get("/dashboard").status_code, 200)

            self._login("admin-u")
            adm = self.client.get("/admin")
            with connect() as db:
                staff_b_id = db.execute("SELECT id FROM staff_accounts WHERE username='staff-b'").fetchone()["id"]
            rev = self.client.post("/admin/staff/revoke", data={"staff_id": str(staff_b_id), "csrf_token": _csrf(adm)})
            self.assertEqual(rev.status_code, 303)

            self.assertEqual(client_b.get("/dashboard").status_code, 303)

        # Idle timeout expires stale session
        from app.auth import IDLE_SECONDS
        dash_a = self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": _csrf(dash_a)})
        self._login("staff-b")
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        with connect() as db:
            db.execute("UPDATE staff_sessions SET last_seen_at=?", (int(time.time()) - IDLE_SECONDS - 10,))
        self.assertEqual(self.client.get("/dashboard").status_code, 303)

    def test_sample_payload_splits_two_decimal_ocr_separator_and_job_recovery(self):
        from app.extraction import sample_payload
        from app.jobs import recover_interrupted_jobs

        raw_line = "Line 1: Office Paper | 3 | 102.23 | 18 | 306.6910.00 | 0.00 | 55.20 | 361.89"
        parsed = sample_payload(raw_line)
        self.assertEqual(len(parsed["lines"]), 1)
        self.assertEqual(parsed["lines"][0]["taxable"], "306.69")
        self.assertEqual(parsed["lines"][0]["cgst"], "0.00")
        self.assertEqual(parsed["lines"][0]["total"], "361.89")

        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            jid = db.execute(
                "INSERT INTO upload_jobs(client_id,year_id,actor,status,total_files) VALUES (1,2,'admin-u','running',1)",
            ).lastrowid
            db.execute(
                "INSERT INTO upload_job_items(job_id,filename,status) VALUES (?,'scan.pdf','processing')",
                (jid,),
            )
        recovered = recover_interrupted_jobs()
        self.assertEqual(recovered, 1)
        with connect() as db:
            job = db.execute("SELECT status, failed_files FROM upload_jobs WHERE id=?", (jid,)).fetchone()
            item = db.execute("SELECT status, error_message FROM upload_job_items WHERE job_id=?", (jid,)).fetchone()
        self.assertEqual(job["status"], "completed_with_errors")
        self.assertEqual(job["failed_files"], 1)
        self.assertEqual(item["status"], "failed")
        self.assertIn("Server restarted", item["error_message"])
