import json

from .db import connect, write_audit, write_invoice
from .schema import Invoice, Line, identity
from .validation import validate

HEADER_FIELDS = tuple(field for field in Invoice.model_fields if field != "lines")
LINE_FIELDS = tuple(Line.model_fields)

STATUS_SQL = """CASE WHEN r.status='approved' THEN 'approved'
    WHEN r.status='pending_approval' AND NOT EXISTS(SELECT 1 FROM validation_results v WHERE v.document_id=d.id) AND i.id IS NOT NULL THEN 'pending_approval'
    WHEN r.status='returned' THEN 'returned'
    WHEN EXISTS(SELECT 1 FROM validation_results v WHERE v.document_id=d.id)
         OR i.id IS NULL THEN 'review_needed' ELSE 'ready' END"""


class ReviewConflict(Exception):
    pass


def fetch_invoice(db, document_id):
    return db.execute("SELECT * FROM invoices WHERE document_id=?", (document_id,)).fetchone()


def fetch_lines(db, invoice_id):
    return db.execute(
        "SELECT * FROM invoice_lines WHERE invoice_id=? ORDER BY line_no", (invoice_id,),
    ).fetchall()


def fetch_issues(db, document_id):
    return db.execute(
        "SELECT code,message FROM validation_results WHERE document_id=? ORDER BY id", (document_id,),
    ).fetchall()


def review_detail(document_id):
    with connect() as db:
        document = db.execute(
            f"""SELECT d.id,d.client_id,d.year_id,d.filename,d.extracted_text,d.read_method,d.extraction_mode,
                       d.draft_json,d.uncertain_fields_json,
                       substr(d.content,1,8) AS signature,
                       c.name AS client,y.label AS year,coalesce(r.revision,0) AS revision,
                       r.approved_at,coalesce(r.review_note,'') AS review_note,{STATUS_SQL} AS status
                FROM documents d JOIN clients c ON c.id=d.client_id
                JOIN financial_years y ON y.id=d.year_id
                LEFT JOIN invoices i ON i.document_id=d.id
                LEFT JOIN document_review r ON r.document_id=d.id
                WHERE d.id=?""", (document_id,),
        ).fetchone()
        if document is None:
            raise KeyError(document_id)
        invoice = fetch_invoice(db, document_id)
        lines = fetch_lines(db, invoice["id"]) if invoice else []
        return dict(document), invoice, lines, fetch_issues(db, document_id)


def _sync_duplicates(db, client_id, year_id, supplier_key, invoice_key):
    group = db.execute(
        """SELECT i.document_id, r.status, i.id AS invoice_id
           FROM invoices i LEFT JOIN document_review r ON r.document_id=i.document_id
           WHERE i.client_id=? AND i.year_id=? AND i.supplier_key=? AND i.invoice_key=?
           ORDER BY CASE WHEN r.status='approved' THEN 0 ELSE 1 END, i.id""",
        (client_id, year_id, supplier_key, invoice_key),
    ).fetchall()
    if not group:
        return
    owner = group[0]["document_id"]
    for row in group:
        document_id = row["document_id"]
        db.execute(
            "DELETE FROM validation_results WHERE document_id=? AND code='DUPLICATE'", (document_id,),
        )
        if document_id != owner:
            db.execute(
                "INSERT INTO validation_results(document_id,code,message) VALUES (?,'DUPLICATE',?)",
                (document_id, f"Invoice identity already exists in this client and financial year (document #{owner})."),
            )
        if row["status"] not in (None, "approved"):
            db.execute(
                """UPDATE document_review SET status=CASE WHEN EXISTS(
                       SELECT 1 FROM validation_results WHERE document_id=?
                   ) THEN 'review_needed' ELSE 'ready' END WHERE document_id=?""",
                (document_id, document_id),
            )


def save_review(document_id: int, revision: int, invoice: Invoice, action: str, *,
                actor: str = 'system', note: str = '') -> list[tuple[str, str]]:
    if action not in {"save", "submit", "approve", "return"}:
        raise ValueError("Choose Save and revalidate, Submit, Return, or Approve.")
    clean_note = note.strip()[:500]
    if action == "return" and not clean_note:
        raise ValueError("Enter a reason before returning an invoice for correction.")
    rule_errors = validate(invoice)
    supplier_key, invoice_key = identity(invoice)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        doc = db.execute(
            """SELECT d.client_id,d.year_id,r.status,coalesce(r.revision,0) AS revision
               FROM documents d LEFT JOIN document_review r ON r.document_id=d.id WHERE d.id=?""",
            (document_id,),
        ).fetchone()
        if doc is None:
            raise KeyError(document_id)
        if doc["status"] == "approved":
            raise ReviewConflict("This invoice is approved and locked for export.")
        if doc["revision"] != revision:
            raise ReviewConflict("This invoice changed after you opened it. Reload the current review before editing.")

        before = fetch_invoice(db, document_id)
        old_header = {key: before[key] for key in HEADER_FIELDS} if before else {}
        old_lines = [
            {key: row[key] for key in LINE_FIELDS} for row in fetch_lines(db, before["id"])
        ] if before else []
        new_header = invoice.model_dump(exclude={"lines"})
        new_lines = [line.model_dump() for line in invoice.lines]
        scope = (doc["client_id"], doc["year_id"])
        write_invoice(db, document_id, *scope, invoice, before["id"] if before else None)
        db.execute("UPDATE documents SET uncertain_fields_json='[]' WHERE id=?", (document_id,))
        db.execute("DELETE FROM validation_results WHERE document_id=?", (document_id,))
        db.executemany(
            "INSERT INTO validation_results(document_id,code,message) VALUES (?,?,?)",
            [(document_id, code, message) for code, message in rule_errors],
        )
        old_identity = (before["supplier_key"], before["invoice_key"]) if before else None
        new_identity = (supplier_key, invoice_key)
        if old_identity and old_identity != new_identity:
            _sync_duplicates(db, *scope, *old_identity)
        _sync_duplicates(db, *scope, *new_identity)
        issues = [(row["code"], row["message"]) for row in fetch_issues(db, document_id)]
        approved = action == "approve" and not issues
        if action == "return":
            status = "returned"
        elif approved:
            status = "approved"
        elif action == "submit" and not issues:
            status = "pending_approval"
        else:
            status = "review_needed" if issues else "ready"
        db.execute(
            """INSERT INTO document_review(document_id,status,revision,approved_at,review_note)
               VALUES (?,?,?,CASE WHEN ? THEN CURRENT_TIMESTAMP END,?)
               ON CONFLICT(document_id) DO UPDATE SET status=excluded.status,
                   revision=excluded.revision, approved_at=excluded.approved_at,
                   review_note=excluded.review_note""",
            (document_id, status, revision + 1, approved, clean_note if action == "return" else ""),
        )
        changes = {key: {"before": old_header.get(key), "after": value}
                   for key, value in new_header.items() if old_header.get(key) != value}
        for index in range(max(len(old_lines), len(new_lines))):
            before_line = old_lines[index] if index < len(old_lines) else {}
            after_line = new_lines[index] if index < len(new_lines) else {}
            for field in LINE_FIELDS:
                if before_line.get(field) != after_line.get(field):
                    changes[f"line {index + 1}.{field}"] = {
                        "before": before_line.get(field), "after": after_line.get(field),
                    }
        event = (
            "approved" if approved else
            "returned" if action == "return" else
            "submitted" if status == "pending_approval" else
            "review_saved"
        )
        details = {"requested_action": action, "status": status, "changes": changes}
        if clean_note:
            details["reason"] = clean_note
        write_audit(db, document_id, event, details, actor)
    return issues


def reopen_review(document_id: int, revision: int, reason: str, *, actor: str = 'system') -> None:
    clean_reason = reason.strip()[:500]
    if not clean_reason:
        raise ValueError("Enter a reason before reopening an approved invoice.")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        doc = db.execute(
            "SELECT status, revision FROM document_review WHERE document_id=?", (document_id,),
        ).fetchone()
        if doc is None:
            raise KeyError(document_id)
        if doc["status"] != "approved":
            raise ReviewConflict("Only approved invoices can be reopened.")
        if doc["revision"] != revision:
            raise ReviewConflict("This invoice changed after you opened it. Reload the current review before editing.")
        db.execute(
            "UPDATE document_review SET status='review_needed', revision=?, approved_at=NULL, review_note=? WHERE document_id=?",
            (revision + 1, clean_reason, document_id),
        )
        write_audit(db, document_id, "reopened", {"status": "review_needed", "reason": clean_reason, "changes": {}}, actor)


def audit_entries(document_id):
    with connect() as db:
        rows = db.execute(
            """SELECT event,actor,created_at,details FROM audit_history
               WHERE document_id=? ORDER BY id DESC LIMIT 50""",
            (document_id,),
        ).fetchall()
    out = []
    for row in rows:
        parsed = json.loads(row["details"])
        out.append(dict(row, changes=parsed.get("changes", {}), reason=parsed.get("reason", "")))
    return out


def list_documents(db, client_id, year_id):
    return db.execute(
        f"""SELECT d.id,d.filename,d.uploaded_at,i.invoice_number,i.invoice_date,{STATUS_SQL} AS status
            FROM documents d LEFT JOIN invoices i ON i.document_id=d.id
            LEFT JOIN document_review r ON r.document_id=d.id
            WHERE d.client_id=? AND d.year_id=?
            ORDER BY CASE ({STATUS_SQL})
                WHEN 'returned' THEN 0
                WHEN 'review_needed' THEN 1
                WHEN 'pending_approval' THEN 2
                WHEN 'ready' THEN 3
                ELSE 4 END, d.id DESC""",
        (client_id, year_id),
    ).fetchall()

