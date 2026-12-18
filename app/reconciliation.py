"""GSTR-2B JSON import and purchase-invoice reconciliation."""

import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO

from .db import connect
from .exports import _csv_text, approved_invoices, parse_month
from .validation import GSTIN

MONEY_FIELDS = ("taxable", "cgst", "sgst", "igst")
OUTCOME_LABELS = {
    "matched": "Matched",
    "mismatch": "Amount/Tax Mismatch",
    "missing_in_books": "Missing in Books",
    "missing_in_2b": "Missing in 2B",
    "manual_review": "Manual Review",
}


class Gstr2bError(ValueError):
    pass


def _paise(value: object, field: str) -> Decimal:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount < Decimal("1000000000000"):
            raise ValueError("Amount outside supported range.")
        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise Gstr2bError(f"Invalid numeric value for {field}.") from exc


def _amounts(row: dict) -> dict[str, Decimal]:
    if "txval" not in row:
        raise Gstr2bError("GSTR-2B invoice or item is missing taxable value ('txval').")
    totals = {"taxable": _paise(row["txval"], "txval")}
    for name, alias in (("cgst", "camt"), ("sgst", "samt"), ("igst", "iamt")):
        if name in row and alias in row and _paise(row[name], name) != _paise(row[alias], alias):
            raise Gstr2bError(f"GSTR-2B invoice has conflicting values for {name}.")
        totals[name] = _paise(row.get(name, row.get(alias, 0)), name)
    return totals


def _norm_gstin(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", "", value).upper()


def _norm_inv(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().upper()


def _parse_rtnprd(value: object) -> str:
    if not isinstance(value, str):
        raise Gstr2bError("GSTR-2B JSON is missing statement period (rtnprd).")
    cleaned = value.strip()
    if re.fullmatch(r"\d{6}", cleaned):
        month, year = cleaned[:2], cleaned[2:]
        return parse_month(f"{year}-{month}") or ""
    if re.fullmatch(r"\d{4}-\d{2}", cleaned):
        return parse_month(cleaned) or ""
    raise Gstr2bError("GSTR-2B statement period (rtnprd) must be in MMYYYY format.")


def _parse_inv_date(value: object) -> str:
    if not isinstance(value, str):
        raise Gstr2bError("GSTR-2B invoice entry is missing invoice date (dt).")
    raw = value.strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise Gstr2bError(f"Unsupported GSTR-2B invoice date '{raw}'. Use DD-MM-YYYY or YYYY-MM-DD.")


def parse_gstr2b(raw_bytes: bytes, expected_gstin: str, selected_period: str | None) -> tuple[str, str, list[dict]]:
    if not raw_bytes:
        raise Gstr2bError("Upload a non-empty GSTR-2B JSON file.")
    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig"), parse_float=Decimal)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise Gstr2bError("File is not valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict):
        raise Gstr2bError("GSTR-2B file must be a JSON object.")

    root = payload.get("data", payload)
    if not isinstance(root, dict):
        raise Gstr2bError("GSTR-2B 'data' node must be a JSON object.")

    recipient_values = {_norm_gstin(container.get("gstin")) for container in (payload, root)} - {""}
    if len(recipient_values) > 1:
        raise Gstr2bError("GSTR-2B JSON contains conflicting recipient GSTINs.")
    portal_gstin = next(iter(recipient_values), "")
    if not portal_gstin:
        raise Gstr2bError("GSTR-2B JSON is missing recipient GSTIN ('gstin').")
    expected = _norm_gstin(expected_gstin)
    if not expected:
        raise Gstr2bError("Configure a GSTIN for this client in Admin before importing GSTR-2B.")
    if portal_gstin != expected:
        raise Gstr2bError(f"GSTR-2B GSTIN {portal_gstin} does not match client GSTIN {expected}.")

    periods = {_parse_rtnprd(container[key]) for container in (payload, root)
               for key in ("rtnprd", "fp") if key in container}
    if len(periods) != 1:
        raise Gstr2bError("GSTR-2B JSON must identify one statement period (rtnprd or fp).")
    period = periods.pop()
    if selected_period and period != selected_period:
        raise Gstr2bError(f"GSTR-2B statement period {period} does not match selected period {selected_period}.")

    docdata = root.get("docdata")
    if not isinstance(docdata, dict) or "b2b" not in docdata or not isinstance(docdata["b2b"], list):
        raise Gstr2bError("GSTR-2B JSON must contain 'docdata.b2b' as a list of supplier entries.")

    entries: list[dict] = []
    for supplier in docdata["b2b"]:
        if not isinstance(supplier, dict):
            raise Gstr2bError("Each entry in 'docdata.b2b' must be a JSON object.")
        ctin = _norm_gstin(supplier.get("ctin"))
        invs = supplier.get("inv")
        if not GSTIN.fullmatch(ctin) or not isinstance(invs, list):
            raise Gstr2bError("Each supplier in 'docdata.b2b' requires a valid-format GSTIN ('ctin') and an 'inv' list.")
        for inv in invs:
            if not isinstance(inv, dict):
                raise Gstr2bError("Each GSTR-2B invoice must be a JSON object.")
            inv_type = str(inv.get("typ", "R")).strip().upper()
            if inv_type not in {"R", ""}:
                raise Gstr2bError(f"Unsupported GSTR-2B B2B invoice type '{inv_type}'. Only regular ('R') invoices are supported.")
            inum = _norm_inv(inv.get("inum"))
            if not inum:
                raise Gstr2bError("GSTR-2B invoice entry is missing invoice number ('inum').")
            inv_date = _parse_inv_date(inv.get("dt"))
            reverse_charge = str(inv.get("rev", "N")).strip().upper()
            if reverse_charge not in {"Y", "N"}:
                raise Gstr2bError("GSTR-2B reverse charge flag ('rev') must be Y or N.")
            items = inv.get("items", [])
            if not isinstance(items, list):
                raise Gstr2bError("GSTR-2B invoice items must be a list.")
            if items:
                totals = {field: Decimal("0.00") for field in MONEY_FIELDS}
                for item in items:
                    if not isinstance(item, dict):
                        raise Gstr2bError("Each GSTR-2B invoice item must be a JSON object.")
                    for field, amount in _amounts(item).items():
                        totals[field] += amount
            else:
                totals = _amounts(inv)
            review_notes = []
            if reverse_charge == "Y":
                review_notes.append("Reverse-charge invoice requires manual review.")
            tax_rows = [inv, *items]
            if any(_paise(row[key], key) > 0 for row in tax_rows for key in ("cess", "csamt") if key in row):
                review_notes.append("Invoice carries cess, which is outside this comparison.")
            entries.append({
                "review_note": " ".join(review_notes),
                "supplier_gstin": ctin,
                "invoice_number": str(inv.get("inum")).strip(),
                "invoice_key": inum,
                "invoice_date": inv_date,
                **{k: format(v, ".2f") for k, v in totals.items()},
            })
    return portal_gstin, period, entries


def _fmt_money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, ".2f")


def reconcile_2b(
    client_id: int, year_id: int, statement_period: str | None,
    filename: str, raw_bytes: bytes, actor: str,
) -> int:
    selected_period = parse_month(statement_period) if statement_period else None
    with connect() as db:
        client = db.execute("SELECT id, name, gstin FROM clients WHERE id=?", (client_id,)).fetchone()
        if client is None:
            raise Gstr2bError("Client not found.")
        year = db.execute("SELECT id, label FROM financial_years WHERE id=?", (year_id,)).fetchone()
        if year is None:
            raise Gstr2bError("Financial year not found.")

    portal_gstin, period, portal_entries = parse_gstr2b(raw_bytes, client["gstin"], selected_period)
    year_match = re.fullmatch(r"(\d{4})\s*[-–]\s*(\d{2}|\d{4})", year["label"].strip())
    if year_match:
        first_year = int(year_match[1])
        if not f"{first_year}-04" <= period <= f"{first_year + 1}-03":
            raise Gstr2bError(f"Statement period {period} falls outside financial year {year['label']}.")
    file_hash = hashlib.sha256(raw_bytes).hexdigest()

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current_client = db.execute("SELECT gstin FROM clients WHERE id=?", (client_id,)).fetchone()
        if current_client is None or _norm_gstin(current_client["gstin"]) != portal_gstin:
            raise Gstr2bError("The client's GSTIN changed during this import. Check the settings and try again.")
        book_rows = approved_invoices(client_id, year_id, connection=db)
        book_by_key: dict[tuple[str, str, str], list] = defaultdict(list)
        for row in book_rows:
            book_by_key[(row["supplier_key"], row["invoice_key"], row["invoice_date"])].append(row)

        portal_by_key: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for entry in portal_entries:
            portal_by_key[(entry["supplier_gstin"], entry["invoice_key"], entry["invoice_date"])].append(entry)

        items: list[dict] = []
        matched_book_ids: set[int] = set()

        for key in sorted(set(portal_by_key) | set(book_by_key)):
            b_list = book_by_key.get(key, [])
            p_list = portal_by_key.get(key, [])
            if not p_list:
                continue
            ambiguous = len(b_list) > 1 or len(p_list) > 1
            review_reasons = list(dict.fromkeys(entry["review_note"] for entry in p_list if entry["review_note"]))
            if ambiguous:
                review_reasons.append(
                    f"Ambiguous candidate: {len(b_list)} book record(s) and {len(p_list)} portal record(s) share this key."
                )
            if review_reasons:
                for b in b_list:
                    matched_book_ids.add(b["document_id"])
                p0 = p_list[0]
                b0 = b_list[0] if b_list else None
                items.append({
                    "outcome": "manual_review",
                    "supplier_gstin": p0["supplier_gstin"],
                    "invoice_number": p0["invoice_number"],
                    "invoice_date": p0["invoice_date"],
                    "document_id": b0["document_id"] if b0 else None,
                    **{f"book_{f}": b0[f] if b0 else None for f in MONEY_FIELDS},
                    **{f"portal_{f}": p0[f] for f in MONEY_FIELDS},
                    **{f"diff_{f}": None for f in MONEY_FIELDS},
                    "notes": " ".join(review_reasons),
                })
                continue
            if not b_list:
                p0 = p_list[0]
                items.append({
                    "outcome": "missing_in_books",
                    "supplier_gstin": p0["supplier_gstin"],
                    "invoice_number": p0["invoice_number"],
                    "invoice_date": p0["invoice_date"],
                    "document_id": None,
                    **{f"book_{f}": None for f in MONEY_FIELDS},
                    **{f"portal_{f}": p0[f] for f in MONEY_FIELDS},
                    **{f"diff_{f}": _fmt_money(-Decimal(p0[f])) for f in MONEY_FIELDS},
                    "notes": "Present in GSTR-2B but not found among approved purchase invoices.",
                })
                continue

            b0, p0 = b_list[0], p_list[0]
            matched_book_ids.add(b0["document_id"])
            diffs = {f: Decimal(b0[f]) - Decimal(p0[f]) for f in MONEY_FIELDS}
            all_zero = all(d == Decimal("0.00") for d in diffs.values())
            if all_zero:
                note = "All compared values agree."
            else:
                parts = [
                    f"{f.upper()} differs ({'+' if diffs[f] > 0 else ''}{diffs[f]:.2f}: Books {Decimal(b0[f]):.2f} vs 2B {Decimal(p0[f]):.2f})"
                    for f in MONEY_FIELDS if diffs[f] != Decimal("0.00")
                ]
                note = "; ".join(parts) + "."
            items.append({
                "outcome": "matched" if all_zero else "mismatch",
                "supplier_gstin": b0["supplier_gstin"],
                "invoice_number": b0["invoice_number"],
                "invoice_date": b0["invoice_date"],
                "document_id": b0["document_id"],
                **{f"book_{f}": format(Decimal(b0[f]), ".2f") for f in MONEY_FIELDS},
                **{f"portal_{f}": p0[f] for f in MONEY_FIELDS},
                **{f"diff_{f}": _fmt_money(diffs[f]) for f in MONEY_FIELDS},
                "notes": note,
            })

        for row in book_rows:
            if row["document_id"] in matched_book_ids:
                continue
            if row["invoice_date"][:7] != period:
                continue
            items.append({
                "outcome": "missing_in_2b",
                "supplier_gstin": row["supplier_gstin"],
                "invoice_number": row["invoice_number"],
                "invoice_date": row["invoice_date"],
                "document_id": row["document_id"],
                **{f"book_{f}": format(Decimal(row[f]), ".2f") for f in MONEY_FIELDS},
                **{f"portal_{f}": None for f in MONEY_FIELDS},
                **{f"diff_{f}": format(Decimal(row[f]), ".2f") for f in MONEY_FIELDS},
                "notes": f"Approved in books for {period} but absent from GSTR-2B.",
            })

        summary = dict(Counter(item["outcome"] for item in items))
        run_id = db.execute(
            """INSERT INTO reconciliation_runs(
                   client_id,year_id,client_gstin,statement_period,source_filename,file_sha256,imported_by,summary_json
               ) VALUES (?,?,?,?,?,?,?,?)""",
            (client_id, year_id, portal_gstin, period, filename, file_hash, actor, json.dumps(summary)),
        ).lastrowid
        db.executemany(
            """INSERT INTO reconciliation_items(
                   run_id,outcome,supplier_gstin,invoice_number,invoice_date,document_id,
                   book_taxable,book_cgst,book_sgst,book_igst,
                   portal_taxable,portal_cgst,portal_sgst,portal_igst,
                   diff_taxable,diff_cgst,diff_sgst,diff_igst,notes
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    run_id, item["outcome"], item["supplier_gstin"], item["invoice_number"],
                    item["invoice_date"], item["document_id"],
                    item["book_taxable"], item["book_cgst"], item["book_sgst"], item["book_igst"],
                    item["portal_taxable"], item["portal_cgst"], item["portal_sgst"], item["portal_igst"],
                    item["diff_taxable"], item["diff_cgst"], item["diff_sgst"], item["diff_igst"],
                    item["notes"],
                )
                for item in items
            ],
        )
    return run_id


def reconciliation_csv(run: dict, items: list) -> str:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow((
        "run_id", "client", "financial_year", "client_gstin", "statement_period",
        "outcome", "supplier_gstin", "invoice_number", "invoice_date", "document_id",
        "book_taxable", "book_cgst", "book_sgst", "book_igst",
        "portal_taxable", "portal_cgst", "portal_sgst", "portal_igst",
        "diff_taxable", "diff_cgst", "diff_sgst", "diff_igst", "notes",
    ))
    for item in items:
        writer.writerow((
            run["id"], _csv_text(run["client_name"]), _csv_text(run["year_label"]),
            _csv_text(run["client_gstin"]), _csv_text(run["statement_period"]),
            _csv_text(OUTCOME_LABELS.get(item["outcome"], item["outcome"])),
            _csv_text(item["supplier_gstin"]), _csv_text(item["invoice_number"]),
            _csv_text(item["invoice_date"]), item["document_id"] or "",
            *(item[f"book_{f}"] or "" for f in MONEY_FIELDS),
            *(item[f"portal_{f}"] or "" for f in MONEY_FIELDS),
            *(item[f"diff_{f}"] or "" for f in MONEY_FIELDS),
            _csv_text(item["notes"]),
        ))
    return output.getvalue()


RESOLUTION_STATUSES = ("open", "accepted", "disputed", "resolved")


def resolve_reconciliation_item(
    run_id: int, item_id: int, resolution_status: str, resolution_note: str, actor: str,
) -> None:
    if resolution_status not in RESOLUTION_STATUSES:
        raise Gstr2bError(f"Resolution status must be one of: {', '.join(RESOLUTION_STATUSES)}.")
    clean_note = resolution_note.strip()[:500]
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute(
            "SELECT id, invoice_number FROM reconciliation_items WHERE id=? AND run_id=?",
            (item_id, run_id),
        ).fetchone()
        if item is None:
            raise KeyError(item_id)
        db.execute(
            """UPDATE reconciliation_items
               SET resolution_status=?, resolution_note=?, resolved_by=?, resolved_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (resolution_status, clean_note, actor, item_id),
        )
        from .db import write_admin_audit
        write_admin_audit(db, actor, "reconciliation_resolved", {
            "run_id": run_id,
            "item_id": item_id,
            "invoice_number": item["invoice_number"],
            "resolution_status": resolution_status,
            "resolution_note": clean_note,
        })
