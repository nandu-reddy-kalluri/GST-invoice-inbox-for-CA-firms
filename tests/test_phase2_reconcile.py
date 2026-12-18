import importlib.util
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.db import connect, initialize, persist
from app.reconciliation import Gstr2bError, parse_gstr2b, reconcile_2b
from app.review import save_review
from app.schema import Invoice
from scripts.generate_samples import sample

PASSWORD = "fixture-staff-password"
HAS_APP = all(importlib.util.find_spec(name) for name in ("fastapi", "multipart", "pypdf"))


def _csrf(response):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
    assert match
    return match.group(1)


def _make_2b(gstin="27AABCS1429B1ZU", rtnprd="042026", invs=None):
    return json.dumps({
        "data": {
            "gstin": gstin,
            "rtnprd": rtnprd,
            "docdata": {
                "b2b": [{
                    "ctin": "27FICPN0123Q1Z1",
                    "inv": invs or [],
                }],
            },
        },
    }).encode("utf-8")


class Gstr2bInputTests(unittest.TestCase):
    def test_portal_envelope_and_tax_item_aliases(self):
        document = json.loads(_make_2b(invs=[{
            "inum": "INV-0001", "dt": "01-04-2026",
            "items": [{"txval": 202.46, "camt": 18.22, "samt": 18.22, "iamt": 0}],
        }]))
        root = document["data"]
        document["gstin"] = root.pop("gstin")
        document["fp"] = root.pop("rtnprd")
        _, period, [invoice] = parse_gstr2b(json.dumps(document).encode("utf-8-sig"), document["gstin"], None)
        self.assertEqual(period, "2026-04")
        self.assertEqual((invoice["cgst"], invoice["sgst"], invoice["igst"]), ("18.22", "18.22", "0.00"))

    def test_incomplete_and_out_of_range_money_is_rejected(self):
        for item in ({"camt": "0.00"}, {"txval": "1e10000"}, {"txval": 100, "camt": 9, "cgst": 1}):
            with self.subTest(item=item), self.assertRaises(Gstr2bError):
                parse_gstr2b(_make_2b(invs=[{"inum": "A-1", "dt": "2026-04-01", "items": [item]}]),
                             "27AABCS1429B1ZU", None)


@unittest.skipUnless(HAS_APP, "FastAPI, python-multipart, and pypdf are required")
class Gstr2bReconciliationTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.auth import upsert_staff
        from app.main import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        env = patch.dict(os.environ, {"GST_DB_PATH": str(self.folder / "recon.sqlite3"), "EXTRACTION_MODE": "sample"})
        env.start()
        self.addCleanup(env.stop)
        client = TestClient(app, follow_redirects=False)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        upsert_staff("staff-a", PASSWORD, [1])
        upsert_staff("staff-b", PASSWORD, [2])

        # Approve sample(1), sample(2), sample(3) for Client 1, FY 2 (2026-27)
        for idx in (1, 2, 3):
            inv = Invoice.model_validate(sample(idx))
            doc_id = persist(1, 2, f"00{idx}.pdf", b"%PDF-1.4", "text", "PDF text", "sample", inv, [], actor="staff-a")
            save_review(doc_id, 0, inv, "approve", actor="staff-a")

    def test_reverse_charge_and_cess_require_review_even_when_amounts_agree(self):
        payload = _make_2b(invs=[
            {"inum": "INV-0001", "dt": "01-04-2026", "rev": "Y",
             "txval": "202.46", "cgst": "18.22", "sgst": "18.22", "igst": 0},
            {"inum": "INV-0002", "dt": "02-04-2026",
             "items": [{"txval": "306.69", "igst": "55.20", "csamt": "1.00"}]},
        ])
        run = reconcile_2b(1, 2, "2026-04", "review.json", payload, "staff-a")
        with connect() as db:
            rows = db.execute(
                "SELECT invoice_number, outcome, notes FROM reconciliation_items WHERE run_id=?",
                (run,),
            ).fetchall()
        results = {row["invoice_number"]: row for row in rows}
        for number, reason in (("INV-0001", "Reverse-charge"), ("INV-0002", "cess")):
            self.assertEqual(results[number]["outcome"], "manual_review")
            self.assertIn(reason, results[number]["notes"])
        self.assertEqual(results["INV-0003"]["outcome"], "missing_in_2b")

    def test_client_gstin_change_during_import_is_rejected(self):
        def parse_then_edit(*args):
            result = parse_gstr2b(*args)
            with connect() as db:
                db.execute("UPDATE clients SET gstin=? WHERE id=?", ("29AABCS1429B1ZQ", 1))
            return result

        with patch("app.reconciliation.parse_gstr2b", side_effect=parse_then_edit):
            with self.assertRaisesRegex(Gstr2bError, "GSTIN changed"):
                reconcile_2b(1, 2, "2026-04", "review.json", _make_2b(), "staff-a")
        with connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reconciliation_runs").fetchone()[0], 0)

    def test_four_outcomes_repeated_import_and_csv(self):
        payload = _make_2b(invs=[
            # 1) Matched with sample(1)
            {"inum": "INV-0001", "dt": "01-04-2026", "typ": "R",
             "items": [{"txval": 202.46, "cgst": 18.22, "sgst": 18.22, "igst": 0}]},
            # 2) Mismatch with sample(2) (igst 54.20 vs 55.20)
            {"inum": "INV-0002", "dt": "02-04-2026", "typ": "R",
             "items": [{"txval": 306.69, "cgst": 0, "sgst": 0, "igst": 54.20}]},
            # 3) Missing in books
            {"inum": "INV-0999", "dt": "15-04-2026", "typ": "R",
             "items": [{"txval": 500.00, "cgst": 45.00, "sgst": 45.00, "igst": 0}]},
            # sample(3) INV-0003 is approved in 2026-04 -> Missing in 2B
        ])
        login = self.client.get("/login")
        self.client.post("/login", data={"username": "staff-a", "password": PASSWORD, "csrf_token": _csrf(login)})
        page = self.client.get("/reconcile")
        self.assertEqual(page.status_code, 200)

        res = self.client.post(
            "/reconcile",
            data={"client_id": "1", "year_id": "2", "statement_period": "2026-04", "csrf_token": _csrf(page)},
            files={"file": ("gstr2b.json", payload, "application/json")},
        )
        self.assertEqual(res.status_code, 303)
        run_id = int(res.headers["location"].split("run_id=")[-1])

        detail = self.client.get(f"/reconcile?run_id={run_id}")
        self.assertEqual(detail.status_code, 200)
        for label in ("Matched", "Amount/Tax Mismatch", "Missing in Books", "Missing in 2B", "INV-0001", "INV-0002", "INV-0999", "INV-0003"):
            self.assertIn(label, detail.text)

        # Repeated import is safe and flags notice
        res2 = self.client.post(
            "/reconcile",
            data={"client_id": "1", "year_id": "2", "statement_period": "2026-04", "csrf_token": _csrf(detail)},
            files={"file": ("gstr2b.json", payload, "application/json")},
        )
        self.assertEqual(res2.status_code, 303)
        run_id2 = int(res2.headers["location"].split("run_id=")[-1])
        detail2 = self.client.get(f"/reconcile?run_id={run_id2}")
        self.assertIn("already imported", detail2.text)

        csv_resp = self.client.get(f"/reconcile/{run_id}/export.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("Amount/Tax Mismatch", csv_resp.text)
        self.assertIn("1.00", csv_resp.text)

        # Cross-client access blocked for staff-b
        self.client.post("/logout", data={"csrf_token": _csrf(detail2)})
        login_b = self.client.get("/login")
        self.client.post("/login", data={"username": "staff-b", "password": PASSWORD, "csrf_token": _csrf(login_b)})
        self.assertEqual(self.client.get(f"/reconcile?run_id={run_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/reconcile/{run_id}/export.csv").status_code, 404)

    def test_rejects_wrong_gstin_and_invalid_format(self):
        wrong_gstin = _make_2b(gstin="29AABCS1429B1ZQ")
        with self.assertRaises(Gstr2bError):
            reconcile_2b(1, 2, "2026-04", "bad.json", wrong_gstin, "staff-a")

        unsupported_type = _make_2b(invs=[{"inum": "INV-0001", "dt": "01-04-2026", "typ": "SEZWP", "items": []}])
        with self.assertRaises(Gstr2bError):
            reconcile_2b(1, 2, "2026-04", "sez.json", unsupported_type, "staff-a")

        # Duplicate portal entries route to manual_review
        dup_2b = _make_2b(invs=[
            {"inum": "INV-0001", "dt": "01-04-2026", "typ": "R", "items": [{"txval": 202.46, "cgst": 18.22, "sgst": 18.22, "igst": 0}]},
            {"inum": "INV-0001", "dt": "01-04-2026", "typ": "R", "items": [{"txval": 202.46, "cgst": 18.22, "sgst": 18.22, "igst": 0}]},
        ])
        run_id = reconcile_2b(1, 2, "2026-04", "dup.json", dup_2b, "staff-a")
        with connect() as db:
            outcomes = [r["outcome"] for r in db.execute("SELECT outcome FROM reconciliation_items WHERE run_id=?", (run_id,))]
        self.assertIn("manual_review", outcomes)
