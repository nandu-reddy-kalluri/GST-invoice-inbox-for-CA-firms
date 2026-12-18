"""Export approved purchase invoices for one client and financial year."""

import csv
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from io import StringIO
from xml.etree import ElementTree as ET

from .db import connect
from .validation import STATES

MONEY_FIELDS = ("taxable", "cgst", "sgst", "igst", "rounding", "grand_total")
CSV_FIELDS = (
    "client", "financial_year", "document_id", "invoice_number", "invoice_date",
    "supplier_gstin", "supplier_state", "pos_code", "pos_name", *MONEY_FIELDS,
)
LEDGER_DEFAULTS = {
    "taxable": ("TALLY_PURCHASE_LEDGER", "Purchase"),
    "cgst": ("TALLY_CGST_LEDGER", "Input CGST"),
    "sgst": ("TALLY_SGST_LEDGER", "Input SGST"),
    "igst": ("TALLY_IGST_LEDGER", "Input IGST"),
    "rounding": ("TALLY_ROUNDING_LEDGER", "Round Off"),
}
XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def parse_month(month: str | None) -> str | None:
    if month in (None, ""):
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        try:
            date.fromisoformat(f"{month}-01")
            return month
        except ValueError:
            pass
    raise ValueError("Enter a valid purchase month in YYYY-MM format.")


def approved_invoices(
    client_id: int, year_id: int, month: str | None = None, *, connection: sqlite3.Connection | None = None,
) -> list[sqlite3.Row]:
    month = parse_month(month)
    with (connect() if connection is None else nullcontext(connection)) as db:
        return db.execute(
            """SELECT i.*, c.name AS client, y.label AS financial_year
                 FROM invoices AS i
                 JOIN document_review AS r
                   ON r.document_id=i.document_id AND r.status='approved'
                 JOIN clients AS c ON c.id=i.client_id
                 JOIN financial_years AS y ON y.id=i.year_id
                WHERE i.client_id=? AND i.year_id=?
                  AND (? IS NULL OR substr(i.invoice_date, 1, 7)=?)
                  AND NOT EXISTS (
                      SELECT 1 FROM validation_results AS issue WHERE issue.document_id=i.document_id
                  )
                ORDER BY i.invoice_date, i.document_id""",
            (client_id, year_id, month, month),
        ).fetchall()


def purchase_register(rows: list[sqlite3.Row]) -> dict:
    totals = {field: sum((Decimal(row[field]) for row in rows), Decimal("0.00")) for field in MONEY_FIELDS}
    return {"rows": rows, "count": len(rows), "totals": totals}


def _csv_text(value: object) -> str:
    text = str(value)
    # Spreadsheet applications may execute an untrusted imported cell as a formula.
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def purchase_csv(rows: list[sqlite3.Row]) -> str:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(CSV_FIELDS)
    for row in rows:
        writer.writerow([
            format(Decimal(row[field]), ".2f") if field in MONEY_FIELDS else _csv_text(row[field])
            for field in CSV_FIELDS
        ])
    return output.getvalue()



def monthly_register(rows: list[sqlite3.Row]) -> list[dict]:
    by_month = defaultdict(list)
    for row in rows:
        by_month[row["invoice_date"][:7]].append(row)
    months = []
    for month, invoices in sorted(by_month.items()):
        register = purchase_register(invoices)
        months.append({"month": month, "count": register["count"], "totals": register["totals"]})
    return months


def supplier_summary(rows: list[sqlite3.Row]) -> list[dict]:
    by_supplier = defaultdict(list)
    for row in rows:
        by_supplier[row["supplier_gstin"]].append(row)
    out = []
    for gstin, invoices in sorted(by_supplier.items()):
        register = purchase_register(invoices)
        out.append({"supplier_gstin": gstin, "count": register["count"], "totals": register["totals"]})
    return out


def register_csv(months: list[dict]) -> str:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("month", "count", *MONEY_FIELDS))
    for month in months:
        writer.writerow((
            month["month"], month["count"],
            *(format(month["totals"][field], ".2f") for field in MONEY_FIELDS),
        ))
    return output.getvalue()


def _supplier_ledgers() -> dict[str, str]:
    try:
        values = json.loads(os.getenv("TALLY_SUPPLIER_LEDGERS", "{}"))
    except ValueError as exc:
        raise ValueError("TALLY_SUPPLIER_LEDGERS must be a JSON object mapping GSTINs to ledger names.") from exc
    if not isinstance(values, dict) or any(not isinstance(name, str) or not name.strip() for name in values.values()):
        raise ValueError("TALLY_SUPPLIER_LEDGERS must map GSTINs to nonempty ledger names.")
    return {"".join(gstin.split()).upper(): name.strip() for gstin, name in values.items()}


def _text(node: ET.Element, tag: str, value: str) -> None:
    if XML_INVALID.search(value):
        raise ValueError(f"Invalid XML character in Tally field {tag}.")
    ET.SubElement(node, tag).text = value


def _entry(voucher: ET.Element, name: str, amount: Decimal, *, party: bool = False) -> None:
    entry = ET.SubElement(voucher, "LEDGERENTRIES.LIST")
    _text(entry, "LEDGERNAME", name)
    _text(entry, "ISDEEMEDPOSITIVE", "Yes" if amount < 0 else "No")
    _text(entry, "ISPARTYLEDGER", "Yes" if party else "No")
    _text(entry, "AMOUNT", format(amount, ".2f"))


def tally_xml(rows: list[sqlite3.Row], *, client_ledgers: dict | None = None) -> bytes:
    """Make an accounting-mode purchase voucher file for existing Tally ledgers."""
    cfg = client_ledgers or {}
    suppliers = _supplier_ledgers()
    if isinstance(cfg.get("suppliers"), dict):
        for gstin, name in cfg["suppliers"].items():
            if isinstance(name, str) and name.strip():
                suppliers["".join(str(gstin).split()).upper()] = name.strip()
    ledgers = {
        field: (str(cfg.get(field, "")).strip() or os.getenv(variable, "").strip() or default)
        for field, (variable, default) in LEDGER_DEFAULTS.items()
    }
    envelope = ET.Element("ENVELOPE")
    header = ET.SubElement(envelope, "HEADER")
    _text(header, "TALLYREQUEST", "Import Data")
    body = ET.SubElement(envelope, "BODY")
    import_data = ET.SubElement(body, "IMPORTDATA")
    request_desc = ET.SubElement(import_data, "REQUESTDESC")
    _text(request_desc, "REPORTNAME", "Vouchers")
    request_data = ET.SubElement(import_data, "REQUESTDATA")
    for row in rows:
        gstin = row["supplier_key"]
        supplier = suppliers.get(gstin, gstin)
        grand_total = Decimal(row["grand_total"])
        posting = {field: -Decimal(row[field]) for field in ledgers}
        if grand_total + sum(posting.values()) != 0:
            raise ValueError(f"Purchase voucher for document #{row['document_id']} does not balance.")
        message = ET.SubElement(request_data, "TALLYMESSAGE")
        voucher = ET.SubElement(
            message, "VOUCHER", VCHTYPE="Purchase", ACTION="Create",
            OBJVIEW="Accounting Voucher View",
        )
        invoice_date = row["invoice_date"].replace("-", "")
        _text(voucher, "DATE", invoice_date)
        _text(voucher, "VOUCHERTYPENAME", "Purchase")
        _text(voucher, "PERSISTEDVIEW", "Accounting Voucher View")
        _text(voucher, "ISINVOICE", "No")
        _text(voucher, "PARTYLEDGERNAME", supplier)
        _text(voucher, "PARTYGSTIN", gstin)
        _text(voucher, "PLACEOFSUPPLY", STATES[row["pos_code"]])
        _text(voucher, "REFERENCE", row["invoice_number"])
        _text(voucher, "REFERENCEDATE", invoice_date)
        _entry(voucher, supplier, grand_total, party=True)
        for field, amount in posting.items():
            if amount:
                _entry(voucher, ledgers[field], amount)

    ET.indent(envelope, space="  ")
    return ET.tostring(envelope, encoding="utf-8", xml_declaration=True)

