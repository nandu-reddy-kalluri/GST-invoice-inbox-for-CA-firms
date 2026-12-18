import json
import os
import re
import sqlite3

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .auth import ROLE_LABELS, ROLES, audit_actor, require_admin, require_csrf, revoke_staff_sessions, upsert_staff
from .db import connect, write_admin_audit
from .validation import GSTIN, checksum

router = APIRouter()


def _admin_context(request: Request, error: str | None = None, notice: str | None = None):
    staff_q = request.query_params.get("staff_q", "").strip().lower()[:80]
    staff_role = request.query_params.get("staff_role", "").strip().lower()
    staff_status = request.query_params.get("staff_status", "").strip().lower()
    audit_q = request.query_params.get("audit_q", "").strip()[:80]
    with connect() as db:
        clients = []
        for row in db.execute("SELECT id, name, gstin, tally_ledgers_json FROM clients ORDER BY id"):
            ledgers = json.loads(row["tally_ledgers_json"] or "{}")
            clients.append({
                "id": row["id"],
                "name": row["name"],
                "gstin": row["gstin"],
                "ledgers": ledgers,
                "suppliers_json": json.dumps(ledgers.get("suppliers", {}), ensure_ascii=False) if ledgers.get("suppliers") else "",
            })
        years = db.execute("SELECT id, label FROM financial_years ORDER BY id").fetchall()
        staff_rows = db.execute(
            """SELECT a.id, a.username, a.is_admin, a.role, a.full_name, a.email,
                      a.is_active, a.must_change_password, a.created_at, a.last_login_at,
                      group_concat(c.client_id, ',') AS client_ids
               FROM staff_accounts a
               LEFT JOIN staff_client_access c ON c.staff_id=a.id
               GROUP BY a.id
               ORDER BY a.id""",
        ).fetchall()
        all_staff = [
            {
                "id": row["id"],
                "username": row["username"],
                "is_admin": bool(row["is_admin"]),
                "role": row["role"] or ("admin" if row["is_admin"] else "manager"),
                "full_name": row["full_name"] or "",
                "email": row["email"] or "",
                "is_active": bool(row["is_active"]),
                "must_change_password": bool(row["must_change_password"]),
                "created_at": row["created_at"] or "",
                "last_login_at": row["last_login_at"] or "",
                "client_ids": [int(cid) for cid in row["client_ids"].split(",") if cid] if row["client_ids"] else [],
            }
            for row in staff_rows
        ]
        staff_list = [
            m for m in all_staff
            if (not staff_q or staff_q in m["username"] or staff_q in m["full_name"].lower() or staff_q in m["email"].lower())
            and (not staff_role or m["role"] == staff_role)
            and (not staff_status or (staff_status == "active" and m["is_active"]) or (staff_status == "disabled" and not m["is_active"]))
        ]
        metrics = {
            "total_clients": len(clients),
            "active_staff": sum(1 for m in all_staff if m["is_active"]),
            "total_invoices": db.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "approved_invoices": db.execute("SELECT COUNT(*) FROM document_review WHERE status='approved'").fetchone()[0],
            "extraction_mode": os.getenv("EXTRACTION_MODE", "sample").lower(),
        }
        if audit_q:
            like = f"%{audit_q}%"
            audit_rows = db.execute(
                """SELECT actor, event, details, created_at FROM admin_audit_history
                   WHERE actor LIKE ? OR event LIKE ? OR details LIKE ?
                   ORDER BY id DESC LIMIT 40""",
                (like, like, like),
            )
        else:
            audit_rows = db.execute("SELECT actor, event, details, created_at FROM admin_audit_history ORDER BY id DESC LIMIT 40")
        audit = [{**dict(row), "details": json.loads(row["details"])} for row in audit_rows]
    return {
        "clients": clients,
        "years": years,
        "staff_list": staff_list,
        "roles": ROLES,
        "role_labels": ROLE_LABELS,
        "staff_q": staff_q,
        "staff_role": staff_role,
        "staff_status": staff_status,
        "audit_q": audit_q,
        "metrics": metrics,
        "audit": audit,
        "error": error,
        "notice": notice,
    }


def _render_admin(request: Request, error: str | None = None, notice: str | None = None, status: int = 200):
    return request.app.state.templates.TemplateResponse(
        request=request, name="admin.html", status_code=status,
        context=_admin_context(request, error=error, notice=notice),
    )


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    require_admin(request)
    notices = {
        "client": "Client settings saved.",
        "year": "Financial year added.",
        "staff": "Staff account updated.",
        "revoked": "Active sessions revoked for that staff account.",
    }
    return _render_admin(request, notice=notices.get(request.query_params.get("saved")))


@router.post("/admin/clients", response_class=HTMLResponse)
def save_client(
    request: Request,
    client_id: str = Form(""),
    name: str = Form(""),
    gstin: str = Form(""),
    purchase_ledger: str = Form(""),
    cgst_ledger: str = Form(""),
    sgst_ledger: str = Form(""),
    igst_ledger: str = Form(""),
    rounding_ledger: str = Form(""),
    suppliers_json: str = Form(""),
    csrf_token: str = Form(""),
):
    require_admin(request)
    require_csrf(request, csrf_token)
    try:
        selected_client = int(client_id) if client_id.strip() else None
    except ValueError:
        return _render_admin(request, error="Select a valid client.", status=422)
    if selected_client is not None and not 1 <= selected_client <= (1 << 63) - 1:
        return _render_admin(request, error="Select a valid client.", status=422)
    clean_name = name.strip()
    if not clean_name:
        return _render_admin(request, error="Client name is required.", status=422)
    clean_gstin = re.sub(r"\s+", "", gstin).upper()
    if clean_gstin:
        if not GSTIN.fullmatch(clean_gstin) or checksum(clean_gstin[:-1]) != clean_gstin[-1]:
            return _render_admin(request, error="Client GSTIN must be a valid 15-character GSTIN with a valid checksum.", status=422)

    ledgers: dict = {}
    for key, val in (
        ("taxable", purchase_ledger),
        ("cgst", cgst_ledger),
        ("sgst", sgst_ledger),
        ("igst", igst_ledger),
        ("rounding", rounding_ledger),
    ):
        if val.strip():
            ledgers[key] = val.strip()
    if suppliers_json.strip():
        try:
            parsed_suppliers = json.loads(suppliers_json)
        except ValueError:
            return _render_admin(request, error="Supplier ledgers must be valid JSON mapping GSTINs to ledger names.", status=422)
        if not isinstance(parsed_suppliers, dict) or any(not isinstance(v, str) or not v.strip() for v in parsed_suppliers.values()):
            return _render_admin(request, error="Supplier ledgers must map GSTINs to non-empty ledger names.", status=422)
        ledgers["suppliers"] = {re.sub(r"\s+", "", str(k)).upper(): v.strip() for k, v in parsed_suppliers.items()}

    actor = audit_actor(request)
    ledgers_str = json.dumps(ledgers, ensure_ascii=False)
    try:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if selected_client is not None:
                cid = selected_client
                existing = db.execute("SELECT 1 FROM clients WHERE id=?", (cid,)).fetchone()
                if existing is None:
                    return _render_admin(request, error="Client not found.", status=404)
                db.execute(
                    "UPDATE clients SET name=?, gstin=?, tally_ledgers_json=? WHERE id=?",
                    (clean_name, clean_gstin, ledgers_str, cid),
                )
                write_admin_audit(db, actor, "client_updated", {
                    "client_id": cid, "name": clean_name, "gstin": clean_gstin, "ledgers": ledgers,
                })
            else:
                cid = db.execute(
                    "INSERT INTO clients(name, gstin, tally_ledgers_json) VALUES (?,?,?)",
                    (clean_name, clean_gstin, ledgers_str),
                ).lastrowid
                write_admin_audit(db, actor, "client_created", {
                    "client_id": cid, "name": clean_name, "gstin": clean_gstin, "ledgers": ledgers,
                })
    except sqlite3.IntegrityError as exc:
        if "UNIQUE constraint failed" in str(exc):
            return _render_admin(request, error="A client with that name already exists.", status=422)
        raise
    return RedirectResponse(request.url_for("admin_page").include_query_params(saved="client"), status_code=303)


@router.post("/admin/years", response_class=HTMLResponse)
def add_year(request: Request, label: str = Form(""), csrf_token: str = Form("")):
    require_admin(request)
    require_csrf(request, csrf_token)
    year = re.fullmatch(r"([0-9]{4})\s*[-–]\s*([0-9]{2}|[0-9]{4})", label.strip())
    if year is None:
        return _render_admin(request, error="Enter a financial year such as 2027-28.", status=422)
    following_year = str(int(year[1]) + 1)
    if year[2] not in {following_year, following_year[-2:]}:
        return _render_admin(request, error="A financial year must cover consecutive calendar years.", status=422)
    clean_label = f"{year[1]}-{following_year[-2:]}"
    actor = audit_actor(request)
    try:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            year_id = db.execute("INSERT INTO financial_years(label) VALUES (?)", (clean_label,)).lastrowid
            write_admin_audit(db, actor, "year_added", {"year_id": year_id, "label": clean_label})
    except sqlite3.IntegrityError as exc:
        if "UNIQUE constraint failed" in str(exc):
            return _render_admin(request, error="This financial year already exists.", status=422)
        raise
    return RedirectResponse(request.url_for("admin_page").include_query_params(saved="year"), status_code=303)


@router.post("/admin/staff", response_class=HTMLResponse)
async def save_staff(request: Request):
    require_admin(request)
    async with request.form() as fields:
        require_csrf(request, fields.get("csrf_token"))
        username = str(fields.get("username", "")).strip().lower()
        password = str(fields.get("password", ""))
        raw_role = str(fields.get("role", "")).strip().lower()
        if raw_role in ROLES:
            role = raw_role
            is_admin = role == "admin"
        else:
            is_admin = fields.get("is_admin") == "1"
            role = "admin" if is_admin else "manager"
        full_name = str(fields.get("full_name", "")) if "full_name" in fields else None
        email = str(fields.get("email", "")) if "email" in fields else None
        is_active = fields.get("is_active", "1") != "0"
        must_change_password = fields.get("must_change_password") == "1" if "must_change_password" in fields else None
        raw_clients = fields.getlist("client_ids")
        action = fields.get("staff_action")
    if action not in ("create", "update"):
        return _render_admin(request, error="Refresh the Admin page and use a staff account form.", status=422)
    try:
        client_ids = [int(c) for c in raw_clients]
    except (TypeError, ValueError):
        return _render_admin(request, error="Select valid client IDs.", status=422)
    if not client_ids:
        return _render_admin(request, error="Assign at least one client to the staff account.", status=422)

    try:
        await run_in_threadpool(
            upsert_staff, username, password or None, client_ids,
            replace=(action == "update"), is_admin=is_admin, role=role,
            full_name=full_name, email=email, is_active=is_active,
            must_change_password=must_change_password,
            actor=audit_actor(request), require_existing=(action == "update"),
        )
    except ValueError as exc:
        return _render_admin(request, error=str(exc), status=422)
    return RedirectResponse(request.url_for("admin_page").include_query_params(saved="staff"), status_code=303)


@router.post("/admin/staff/revoke", response_class=HTMLResponse)
def revoke_sessions_route(request: Request, staff_id: int = Form(), csrf_token: str = Form("")):
    require_admin(request)
    require_csrf(request, csrf_token)
    try:
        revoke_staff_sessions(staff_id, actor=audit_actor(request))
    except ValueError as exc:
        return _render_admin(request, error=str(exc), status=404)
    return RedirectResponse(request.url_for("admin_page").include_query_params(saved="revoked"), status_code=303)
