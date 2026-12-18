import csv
import io
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from app.db import connect, initialize, persist
from app.exports import (
    approved_invoices, monthly_register, parse_month, purchase_csv, purchase_register, register_csv, tally_xml,
)
from app.schema import Invoice
from scripts.generate_samples import sample


class ExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {
            "GST_DB_PATH": str(Path(folder.name) / "export-test.sqlite"),
            "TALLY_SUPPLIER_LEDGERS": "{}",
            "TALLY_PURCHASE_LEDGER": "Purchase", "TALLY_CGST_LEDGER": "Input CGST",
            "TALLY_SGST_LEDGER": "Input SGST", "TALLY_IGST_LEDGER": "Input IGST",
            "TALLY_ROUNDING_LEDGER": "Round Off",
        })
        env.start()
        self.addCleanup(env.stop)
        initialize()

    def save(self, number, *, month="04", client_id=1, year_id=2, status=None, settings=None):
        data = sample(number)
        data["invoice_date"] = f"2026-{month}-04"
        data.update(settings or {})
        document = persist(
            client_id, year_id, f"{number}.pdf", b"x", "", "PDF text", "sample",
            Invoice.model_validate(data), [],
        )
        if status is not None:
            with connect() as db:
                db.execute(
                    """INSERT INTO document_review(document_id,status,revision) VALUES (?,?,0)
                       ON CONFLICT(document_id) DO UPDATE SET status=excluded.status""",
                    (document, status),
                )
        return document

    def test_csv_and_register_filter_and_reconcile(self):
        april_a = self.save(1, status="approved")
        self.save(2)
        self.save(3, status="approved", month="05")
        self.save(4, status="approved", client_id=2)
        self.save(5, status="approved", year_id=1)
        april_b = self.save(6, status="approved")
        self.save(7, status="approved", settings={"grand_total": "999.00"})
        rows = approved_invoices(1, 2, "2026-04")
        self.assertEqual([r["document_id"] for r in rows], [april_a, april_b])

        csv_rows = list(csv.DictReader(io.StringIO(purchase_csv(rows))))
        register = purchase_register(rows)
        self.assertEqual(register["count"], 2)
        for field, total in register["totals"].items():
            self.assertEqual(total, sum(Decimal(r[field]) for r in csv_rows))
        self.assertEqual(register["totals"]["grand_total"],
                         Decimal(sample(1)["grand_total"]) + Decimal(sample(6)["grand_total"]))
        self.assertEqual(len(approved_invoices(1, 2)), 3)

    def test_monthly_register_groups_and_reconciles(self):
        self.save(1, status="approved", month="05")
        self.save(2, status="approved", month="04")
        self.save(3, status="approved", month="05")
        self.save(4, month="06")
        rows = approved_invoices(1, 2)
        months = monthly_register(rows)
        self.assertEqual([(m["month"], m["count"]) for m in months], [("2026-04", 1), ("2026-05", 2)])
        summary_rows = list(csv.DictReader(io.StringIO(register_csv(months))))
        for field, total in purchase_register(rows)["totals"].items():
            self.assertEqual(sum(Decimal(row[field]) for row in summary_rows), total)
        self.assertEqual(monthly_register([]), [])
        self.assertEqual(list(csv.DictReader(io.StringIO(register_csv([])))), [])

    def test_tally_envelope_vouchers_and_balanced_ledgers(self):
        self.save(1, status="approved", settings={"rounding": "0.10", "grand_total": "239.00"})
        self.save(2, status="approved")
        self.save(3, status="approved", settings={"rounding": "-0.24", "grand_total": "487.00"})
        rows = approved_invoices(1, 2)
        supplier = rows[0]["supplier_key"]
        with patch.dict(os.environ, {"TALLY_SUPPLIER_LEDGERS": json.dumps({supplier: "Vendor & Partners"})}):
            root = ET.fromstring(tally_xml(rows))
        self.assertEqual(root.tag, "ENVELOPE")
        self.assertEqual(root.findtext("HEADER/TALLYREQUEST"), "Import Data")
        self.assertEqual(root.findtext("BODY/IMPORTDATA/REQUESTDESC/REPORTNAME"), "Vouchers")
        vouchers = root.findall("BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER")
        self.assertEqual(len(vouchers), 3)
        for voucher, invoice in zip(vouchers, rows):
            self.assertEqual(voucher.attrib, {
                "VCHTYPE": "Purchase", "ACTION": "Create", "OBJVIEW": "Accounting Voucher View",
            })
            self.assertEqual(voucher.findtext("VOUCHERTYPENAME"), "Purchase")
            self.assertEqual(voucher.findtext("DATE"), "20260404")
            self.assertEqual(voucher.findtext("REFERENCE"), invoice["invoice_number"])
            self.assertEqual(voucher.findtext("PARTYGSTIN"), invoice["supplier_key"])
            entries = voucher.findall("LEDGERENTRIES.LIST")
            self.assertEqual(sum(Decimal(entry.findtext("AMOUNT")) for entry in entries), 0)
            party, *expense = entries
            self.assertEqual(party.findtext("LEDGERNAME"), "Vendor & Partners")
            self.assertEqual(party.findtext("ISPARTYLEDGER"), "Yes")
            self.assertEqual(Decimal(party.findtext("AMOUNT")), Decimal(invoice["grand_total"]))
            balances = {entry.findtext("LEDGERNAME"): Decimal(entry.findtext("AMOUNT")) for entry in expense}
            self.assertEqual(balances["Purchase"], -Decimal(invoice["taxable"]))
            for entry in entries:
                amount = Decimal(entry.findtext("AMOUNT"))
                self.assertEqual(entry.findtext("ISDEEMEDPOSITIVE"), "Yes" if amount < 0 else "No")
        rounding = vouchers[0].find("LEDGERENTRIES.LIST[LEDGERNAME='Round Off']")
        self.assertEqual(rounding.findtext("AMOUNT"), "-0.10")
        credit = vouchers[2].find("LEDGERENTRIES.LIST[LEDGERNAME='Round Off']")
        self.assertEqual(credit.findtext("AMOUNT"), "0.24")

    def test_month_and_empty_exports(self):
        for value in ("2026-00", "2026-13", "2026-4", "0000-01", "2026-01-01"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_month(value)
        self.assertEqual(parse_month("2026-12"), "2026-12")
        self.assertIsNone(parse_month(""))
        self.assertEqual(purchase_register([])["totals"]["grand_total"], Decimal("0.00"))
        self.assertEqual(list(csv.DictReader(io.StringIO(purchase_csv([])))), [])
        self.assertEqual(ET.fromstring(tally_xml([])).findall(".//VOUCHER"), [])

    def test_csv_protects_spreadsheet_text(self):
        self.save(1, status="approved", settings={"rounding": "0.10", "grand_total": "239.00"})
        row = dict(approved_invoices(1, 2)[0])
        row.update(client="=1+2", invoice_number="-002", rounding="-0.21")
        csv_row = next(csv.DictReader(io.StringIO(purchase_csv([row]))))
        self.assertEqual(csv_row["client"], "'=1+2")
        self.assertEqual(csv_row["invoice_number"], "'-002")
        self.assertEqual(csv_row["rounding"], "-0.21")

    def test_tally_reports_invalid_ledger_configuration(self):
        with patch.dict(os.environ, {"TALLY_SUPPLIER_LEDGERS": "[1]"}):
            with self.assertRaisesRegex(ValueError, "TALLY_SUPPLIER_LEDGERS"):
                tally_xml([])


