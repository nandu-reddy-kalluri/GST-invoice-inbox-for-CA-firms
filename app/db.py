import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .schema import Invoice, identity
from .validation import validate

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  gstin TEXT NOT NULL DEFAULT '',
  tally_ledgers_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS financial_years (id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
  year_id INTEGER NOT NULL REFERENCES financial_years(id), filename TEXT NOT NULL,
  content BLOB NOT NULL, extracted_text TEXT NOT NULL, read_method TEXT NOT NULL,
  extraction_mode TEXT NOT NULL, uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  draft_json TEXT NOT NULL DEFAULT '', uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
  UNIQUE(id, client_id, year_id)
);
CREATE TABLE IF NOT EXISTS invoices (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL UNIQUE,
  client_id INTEGER NOT NULL REFERENCES clients(id), year_id INTEGER NOT NULL REFERENCES financial_years(id),
  supplier_key TEXT NOT NULL, invoice_key TEXT NOT NULL,
  invoice_number TEXT NOT NULL, invoice_date TEXT NOT NULL, supplier_gstin TEXT NOT NULL,
  supplier_state TEXT NOT NULL, pos_code TEXT NOT NULL, pos_name TEXT NOT NULL,
  taxable TEXT NOT NULL, cgst TEXT NOT NULL, sgst TEXT NOT NULL, igst TEXT NOT NULL,
  rounding TEXT NOT NULL, grand_total TEXT NOT NULL,
  FOREIGN KEY(document_id, client_id, year_id) REFERENCES documents(id, client_id, year_id)
);
CREATE INDEX IF NOT EXISTS invoice_identity ON invoices(client_id, year_id, supplier_key, invoice_key);
CREATE TABLE IF NOT EXISTS invoice_lines (
  invoice_id INTEGER NOT NULL REFERENCES invoices(id), line_no INTEGER NOT NULL,
  description TEXT NOT NULL, quantity TEXT NOT NULL, unit_price TEXT NOT NULL,
  tax_rate TEXT NOT NULL, taxable TEXT NOT NULL, cgst TEXT NOT NULL, sgst TEXT NOT NULL,
  igst TEXT NOT NULL, total TEXT NOT NULL, PRIMARY KEY(invoice_id, line_no)
);
CREATE TABLE IF NOT EXISTS validation_results (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
  code TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS issues_by_document ON validation_results(document_id);
CREATE TABLE IF NOT EXISTS document_review (
  document_id INTEGER PRIMARY KEY REFERENCES documents(id),
  status TEXT NOT NULL CHECK(status IN ('ready','review_needed','pending_approval','returned','approved')),
  revision INTEGER NOT NULL,
  approved_at TEXT,
  review_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS export_history (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  year_id INTEGER NOT NULL REFERENCES financial_years(id),
  report_type TEXT NOT NULL,
  month_filter TEXT NOT NULL DEFAULT '',
  row_count INTEGER NOT NULL,
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS audit_history (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
  event TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  actor TEXT NOT NULL DEFAULT 'system'
);
CREATE INDEX IF NOT EXISTS audit_by_document ON audit_history(document_id,id);
CREATE TABLE IF NOT EXISTS reconciliation_runs (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  year_id INTEGER NOT NULL REFERENCES financial_years(id),
  client_gstin TEXT NOT NULL,
  statement_period TEXT NOT NULL,
  source_filename TEXT NOT NULL,
  file_sha256 TEXT NOT NULL,
  imported_by TEXT NOT NULL,
  imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  summary_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS recon_runs_by_scope ON reconciliation_runs(client_id, year_id, statement_period, id DESC);
CREATE TABLE IF NOT EXISTS reconciliation_items (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
  outcome TEXT NOT NULL CHECK(outcome IN ('matched','mismatch','missing_in_books','missing_in_2b','manual_review')),
  supplier_gstin TEXT NOT NULL,
  invoice_number TEXT NOT NULL,
  invoice_date TEXT NOT NULL,
  document_id INTEGER REFERENCES documents(id),
  book_taxable TEXT, book_cgst TEXT, book_sgst TEXT, book_igst TEXT,
  portal_taxable TEXT, portal_cgst TEXT, portal_sgst TEXT, portal_igst TEXT,
  diff_taxable TEXT, diff_cgst TEXT, diff_sgst TEXT, diff_igst TEXT,
  notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS recon_items_by_run ON reconciliation_items(run_id, id);
CREATE TABLE IF NOT EXISTS admin_audit_history (
  id INTEGER PRIMARY KEY,
  actor TEXT NOT NULL,
  event TEXT NOT NULL,
  details TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS upload_jobs (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  year_id INTEGER NOT NULL REFERENCES financial_years(id),
  actor TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','completed','completed_with_errors')),
  total_files INTEGER NOT NULL,
  completed_files INTEGER NOT NULL DEFAULT 0,
  failed_files INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS upload_job_items (
  id INTEGER PRIMARY KEY,
  job_id INTEGER NOT NULL REFERENCES upload_jobs(id) ON DELETE CASCADE,
  filename TEXT NOT NULL,
  file_sha256 TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK(status IN ('queued','processing','done','failed')),
  document_id INTEGER REFERENCES documents(id),
  error_message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS job_items_by_job ON upload_job_items(job_id, id);
"""


@contextmanager
def connect():
    path = Path(os.getenv("GST_DB_PATH", "storage/inbox.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _ensure_column(db, table: str, column: str, ddl: str) -> bool:
    if column in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
        return False
    db.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    return True


def initialize():
    with connect() as db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        _ensure_column(db, "audit_history", "actor", "actor TEXT NOT NULL DEFAULT 'legacy'")
        _ensure_column(db, "documents", "draft_json", "draft_json TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "documents", "uncertain_fields_json", "uncertain_fields_json TEXT NOT NULL DEFAULT '[]'")
        gstin_added = _ensure_column(db, "clients", "gstin", "gstin TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "clients", "tally_ledgers_json", "tally_ledgers_json TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(db, "reconciliation_items", "resolution_status", "resolution_status TEXT NOT NULL DEFAULT 'open'")
        _ensure_column(db, "reconciliation_items", "resolution_note", "resolution_note TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "reconciliation_items", "resolved_by", "resolved_by TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "reconciliation_items", "resolved_at", "resolved_at TEXT")
        rev_sql = (db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='document_review'"
        ).fetchone() or {"sql": ""})["sql"] or ""
        if "pending_approval" not in rev_sql:
            db.execute(
                """CREATE TABLE document_review_new (
                       document_id INTEGER PRIMARY KEY REFERENCES documents(id),
                       status TEXT NOT NULL CHECK(status IN ('ready','review_needed','pending_approval','returned','approved')),
                       revision INTEGER NOT NULL,
                       approved_at TEXT,
                       review_note TEXT NOT NULL DEFAULT ''
                   )"""
            )
            db.execute(
                """INSERT INTO document_review_new(document_id,status,revision,approved_at)
                   SELECT document_id,status,revision,approved_at FROM document_review"""
            )
            db.execute("DROP TABLE document_review")
            db.execute("ALTER TABLE document_review_new RENAME TO document_review")
        db.executemany("INSERT OR IGNORE INTO clients(id,name,gstin) VALUES (?,?,?)",
                       [(1, "Synthetic Client A", "27AABCS1429B1ZU"),
                        (2, "Synthetic Client B", "29AABCS1429B1ZQ")])
        if gstin_added:
            db.execute("UPDATE clients SET gstin='27AABCS1429B1ZU' WHERE id=1 AND name='Synthetic Client A'")
            db.execute("UPDATE clients SET gstin='29AABCS1429B1ZQ' WHERE id=2 AND name='Synthetic Client B'")
        db.executemany("INSERT OR IGNORE INTO financial_years(id,label) VALUES (?,?)",
                       [(1, "2025–26"), (2, "2026–27")])


def persist(client_id, year_id, filename, data, original, method, mode, invoice: Invoice | None, errors, *,
            actor='system', draft_data: dict | None = None, uncertain_fields: list[str] | None = None):
    errors = [*errors, *validate(invoice)] if invoice else list(errors)
    draft_json = json.dumps(draft_data, ensure_ascii=False) if draft_data else ""
    uncertain_json = json.dumps(uncertain_fields or [], ensure_ascii=False)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        document_id = db.execute(
            """INSERT INTO documents(client_id,year_id,filename,content,extracted_text,read_method,extraction_mode,draft_json,uncertain_fields_json)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (client_id, year_id, filename, data, original, method, mode, draft_json, uncertain_json),
        ).lastrowid
        if invoice:
            supplier_key, invoice_key = identity(invoice)
            match = db.execute(
                """SELECT document_id FROM invoices
                   WHERE client_id=? AND year_id=? AND supplier_key=? AND invoice_key=?
                   ORDER BY id LIMIT 1""", (client_id, year_id, supplier_key, invoice_key),
            ).fetchone()
            if match:
                errors.append(("DUPLICATE", f"Invoice identity already exists in this client and financial year (document #{match['document_id']})."))
            write_invoice(db, document_id, client_id, year_id, invoice)
        db.executemany(
            "INSERT INTO validation_results(document_id,code,message) VALUES (?,?,?)",
            [(document_id, code, message) for code, message in errors],
        )
        write_audit(db, document_id, "upload", {"filename": filename}, actor)
        write_audit(db, document_id, "processed",
                    {"read_method": method, "extraction_mode": mode, "issues": len(errors),
                     "uncertain_fields": uncertain_fields or []}, actor)
    return document_id


def write_admin_audit(db, actor: str, event: str, details: dict) -> None:
    db.execute(
        "INSERT INTO admin_audit_history(actor,event,details) VALUES (?,?,?)",
        (actor, event, json.dumps(details, ensure_ascii=False)),
    )



def write_audit(db, document_id, event, details, actor):
    db.execute(
        "INSERT INTO audit_history(document_id,event,details,actor) VALUES (?,?,?,?)",
        (document_id, event, json.dumps(details, ensure_ascii=False), actor),
    )


def write_invoice(db, document_id, client_id, year_id, invoice: Invoice, invoice_id=None):
    supplier_key, invoice_key = identity(invoice)
    fields = invoice.model_dump(exclude={"lines"})
    if invoice_id is None:
        invoice_id = db.execute(
            """INSERT INTO invoices(document_id,client_id,year_id,supplier_key,invoice_key,
               invoice_number,invoice_date,supplier_gstin,supplier_state,pos_code,pos_name,
               taxable,cgst,sgst,igst,rounding,grand_total)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (document_id, client_id, year_id, supplier_key, invoice_key, *fields.values()),
        ).lastrowid
    else:
        db.execute(
            """UPDATE invoices SET supplier_key=?,invoice_key=?,
               invoice_number=?,invoice_date=?,supplier_gstin=?,supplier_state=?,pos_code=?,pos_name=?,
               taxable=?,cgst=?,sgst=?,igst=?,rounding=?,grand_total=? WHERE id=?""",
            (supplier_key, invoice_key, *fields.values(), invoice_id),
        )
        db.execute("DELETE FROM invoice_lines WHERE invoice_id=?", (invoice_id,))
    db.executemany(
        "INSERT INTO invoice_lines VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(invoice_id, index, *line.model_dump().values()) for index, line in enumerate(invoice.lines, 1)],
    )
