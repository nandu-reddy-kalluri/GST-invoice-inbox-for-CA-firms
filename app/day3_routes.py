import json
from collections import Counter
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .auth import audit_actor, require_client, require_csrf, require_permission, require_staff
from .db import connect
from .exports import approved_invoices, monthly_register, parse_month, purchase_csv, purchase_register, register_csv, supplier_summary, tally_xml
from .extraction import LABELS, sample_payload
from .review import HEADER_FIELDS, LINE_FIELDS, ReviewConflict, audit_entries, list_documents, reopen_review, review_detail, save_review
from .schema import Invoice
from .pdf_preview import page_count, render_page

LINE_LABELS = {
    "description": "Description", "quantity": "Quantity", "unit_price": "Unit price",
    "tax_rate": "GST rate (%)", "taxable": "Taxable value", "cgst": "CGST",
    "sgst": "SGST", "igst": "IGST", "total": "Line total",
}
router = APIRouter()


def template(request, name, context, status=200):
    return request.app.state.templates.TemplateResponse(
        request=request, name=name, context=context, status_code=status,
    )


def source_type(content):
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return "application/octet-stream"


def require_document(request, document_id):
    require_permission(request, "invoices.view")
    with connect() as db:
        row = db.execute("SELECT client_id FROM documents WHERE id=?", (document_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Upload not found.")
    require_client(request, row["client_id"])


@router.get("/invoices/{document_id}/source")
def source_document(request: Request, document_id: int):
    require_document(request, document_id)
    with connect() as db:
        document = db.execute("SELECT filename,content FROM documents WHERE id=?", (document_id,)).fetchone()
    if document is None:
        raise HTTPException(404, "Upload not found.")
    media_type = source_type(document["content"])
    disposition = "attachment" if media_type == "application/octet-stream" else "inline"
    return Response(
        document["content"], media_type=media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(document['filename'], safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "frame-ancestors 'self'",
            "Cache-Control": "no-store",
        },
    )



@router.get("/invoices/{document_id}/preview/{page}", name="pdf_preview")
def pdf_preview(request: Request, document_id: int, page: int):
    require_document(request, document_id)
    with connect() as db:
        row = db.execute("SELECT content FROM documents WHERE id=?", (document_id,)).fetchone()
    if not row or not row["content"].startswith(b"%PDF-"):
        raise HTTPException(404, "PDF preview not found.")
    try:
        image = render_page(row["content"], page)
    except IndexError as exc:
        raise HTTPException(404, "PDF page not found.") from exc
    except Exception as exc:
        raise HTTPException(422, "This PDF could not be previewed. Open the original file instead.") from exc
    return Response(image, media_type="image/png", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })

def render_review(request, document_id, values=None, form_issues=(), message=None, status=200):
    require_document(request, document_id)
    try:
        doc, invoice, stored_lines, issues = review_detail(document_id)
    except KeyError as exc:
        raise HTTPException(404, "Upload not found.") from exc
    doc["source_type"] = source_type(doc.pop("signature"))
    pdf_pages = 0
    if doc["source_type"] == "application/pdf":
        with connect() as db:
            source = db.execute("SELECT content FROM documents WHERE id=?", (document_id,)).fetchone()
        if source:
            pdf_pages = page_count(source["content"])
    raw_page = request.query_params.get("page", "1")
    preview_page = int(raw_page) if raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 6 else 1
    preview_page = max(1, min(preview_page, pdf_pages or 1))
    uncertain_fields = json.loads(doc.get("uncertain_fields_json") or "[]")
    if values is None:
        values = dict(invoice) if invoice else {}
        if not values and doc.get("draft_json"):
            values = json.loads(doc["draft_json"])
            values["lines"] = values.get("lines", [])[:100]
        elif not values and doc["extraction_mode"] == "sample":
            values = sample_payload(doc["extracted_text"])
            values["lines"] = values.get("lines", [])[:100]
    # Stored invoice headers and line items come from separate tables. Form
    # submissions and extraction drafts already contain their own line items.
    lines = values.get("lines", [dict(line) for line in stored_lines])
    return template(request, "review.html", {
        "doc": doc, "invoice": values, "lines": lines or [{}], "issues": [*issues, *form_issues],
        "labels": LABELS, "line_labels": LINE_LABELS, "review_status": doc["status"],
        "revision": doc["revision"], "review_error": message, "audit_entries": audit_entries(document_id),
        "uncertain_fields": set(uncertain_fields), "uncertain_list": uncertain_fields,
        "pdf_pages": pdf_pages, "preview_page": preview_page,
    }, status)


@router.get("/invoices/{document_id}/review", response_class=HTMLResponse)
def review_invoice(request: Request, document_id: int):
    messages = {
        "saved": "Changes saved. Validation checks were rerun.",
        "submitted": "Invoice submitted for manager approval.",
        "returned": "Invoice returned for correction.",
        "reopened": "Approved invoice reopened for review.",
        "approved": "Invoice approved and included in exports.",
    }
    return render_review(request, document_id, message=messages.get(request.query_params.get("result")))


@router.post("/invoices/{document_id}/review", response_class=HTMLResponse)
async def update_review(request: Request, document_id: int):
    await run_in_threadpool(require_document, request, document_id)
    async with request.form() as fields:
        require_csrf(request, fields.get("csrf_token"))
        action = fields.get("action")
        revision = fields.get("revision")
        reason = str(fields.get("review_reason", "") or "")
        if action not in ("save", "submit", "approve", "return", "reopen") or not isinstance(revision, str) or not revision.isascii() or not revision.isdecimal() or len(revision) > 12:
            return render_review(request, document_id, message="The review action or revision is invalid.", status=400)
        perm_map = {
            "save": "invoices.edit",
            "submit": "invoices.submit",
            "approve": "invoices.approve",
            "return": "invoices.return",
            "reopen": "invoices.reopen",
        }
        require_permission(request, perm_map[action])
        if action == "reopen":
            try:
                await run_in_threadpool(reopen_review, document_id, int(revision), reason, actor=audit_actor(request))
            except KeyError as exc:
                raise HTTPException(404, "Upload not found.") from exc
            except ValueError as exc:
                return render_review(request, document_id, message=str(exc), status=422)
            except ReviewConflict as exc:
                return render_review(request, document_id, message=str(exc), status=409)
            target = request.url_for("review_invoice", document_id=document_id)
            return RedirectResponse(target.include_query_params(result="reopened"), status_code=303)

        data = {key: fields.get(key, "") for key in HEADER_FIELDS}
        columns = [fields.getlist(f"line_{key}") for key in LINE_FIELDS]
        if len(set(map(len, columns))) != 1:
            return render_review(request, document_id, message="The submitted line fields do not align.", status=400)
        data["lines"] = [dict(zip(LINE_FIELDS, values)) for values in zip(*columns)
                         if any(isinstance(value, str) and value.strip() for value in values)]
    try:
        invoice = Invoice.model_validate(data)
    except ValidationError as exc:
        form_issues = [
            {"code": "FIELD", "message": f"{'.'.join(str(key + 1) if isinstance(key, int) else key for key in error['loc'])}: {error['msg']}"}
            for error in exc.errors(include_input=False, include_url=False)
        ]
        return render_review(request, document_id, data, form_issues, "Correct the highlighted fields before saving.", 422)
    try:
        issues = await run_in_threadpool(
            save_review, document_id, int(revision), invoice, action,
            actor=audit_actor(request), note=reason,
        )
    except KeyError as exc:
        raise HTTPException(404, "Upload not found.") from exc
    except ValueError as exc:
        return render_review(request, document_id, data, (), str(exc), 422)
    except ReviewConflict as exc:
        return render_review(request, document_id, message=str(exc), status=409)

    if action == "approve" and issues:
        return render_review(request, document_id, message="Changes saved. Resolve the validation issues before approval.", status=422)
    if action == "submit" and issues:
        return render_review(request, document_id, message="Changes saved. Resolve the validation issues before submitting for approval.", status=422)
    result_map = {
        "approve": "approved",
        "submit": "submitted",
        "return": "returned",
        "save": "saved",
    }
    target = request.url_for("review_invoice", document_id=document_id)
    return RedirectResponse(target.include_query_params(result=result_map[action]), status_code=303)


def available_scope(request, db, client_id, year_id):
    staff = require_staff(request)
    if client_id is not None:
        require_client(request, client_id)
    clients = [row for row in db.execute("SELECT id,name FROM clients ORDER BY id")
               if row["id"] in staff.client_ids]
    if not clients:
        raise HTTPException(403, "This account has no assigned clients.")
    years = db.execute("SELECT id,label FROM financial_years ORDER BY id").fetchall()
    client = next((row for row in clients if row["id"] == client_id), clients[0] if client_id is None else None)
    year = next((row for row in years if row["id"] == year_id), years[-1] if year_id is None else None)
    if client is None or year is None:
        raise HTTPException(404, "Select an existing client and financial year.")
    return clients, years, client, year


def render_dashboard(request, client_id, year_id, month, error=None, status=200):
    with connect() as db:
        clients, years, client, year = available_scope(request, db, client_id, year_id)
        documents = list_documents(db, client["id"], year["id"])
        failed_uploads = db.execute(
            "SELECT COUNT(*) FROM documents WHERE client_id=? AND year_id=? AND read_method='Read failed'",
            (client["id"], year["id"]),
        ).fetchone()[0]
    counts = Counter(row["status"] for row in documents)
    monthly_totals = monthly_register(approved_invoices(client["id"], year["id"], None))
    q = request.query_params.get("q", "").strip()[:120]
    status_filter = request.query_params.get("status", "")
    if status_filter not in {"review_needed", "ready", "pending_approval", "returned", "approved"}:
        status_filter = ""
    needle = q.casefold()
    filtered = [
        row for row in documents
        if (not status_filter or row["status"] == status_filter)
        and (not needle or any(needle in (row[key] or "").casefold()
                              for key in ("invoice_number", "filename")))
    ]
    return template(request, "dashboard.html", {
        "clients": clients, "years": years, "client_id": client["id"], "year_id": year["id"],
        "counts": counts, "failed_uploads": failed_uploads, "monthly_totals": monthly_totals,
        "documents": filtered, "q": q, "status_filter": status_filter,
        "filtered_documents_count": len(filtered), "month": month, "export_error": error,
    }, status)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, client_id: int | None = None, year_id: int | None = None, month: str | None = None):
    return render_dashboard(request, client_id, year_id, month)


@router.get("/exports/{report}")
def export_file(request: Request, report: str, client_id: int | None = None, year_id: int | None = None, month: str | None = None):
    if report not in {"csv", "tally", "register", "register-csv"}:
        raise HTTPException(404, "Export type not found.")
    require_permission(request, "reports.view" if report == "register" else "exports.generate")
    with connect() as db:
        _, _, client, year = available_scope(request, db, client_id, year_id)
        client_id, year_id = client["id"], year["id"]
        ledger_row = db.execute("SELECT tally_ledgers_json FROM clients WHERE id=?", (client_id,)).fetchone()
        client_ledgers = json.loads(ledger_row["tally_ledgers_json"] or "{}") if ledger_row else {}
    try:
        selected_month = parse_month(month)
        rows = approved_invoices(client_id, year_id, selected_month)
        if report != "register":
            with connect() as db:
                db.execute(
                    """INSERT INTO export_history(client_id,year_id,report_type,month_filter,row_count,actor)
                       VALUES (?,?,?,?,?,?)""",
                    (client_id, year_id, report, selected_month or "", len(rows), audit_actor(request)),
                )
        if report == "register":
            return template(request, "register.html", {
                "register": purchase_register(rows), "months": monthly_register(rows),
                "suppliers": supplier_summary(rows),
                "client": client["name"], "year": year["label"], "client_id": client_id,
                "year_id": year_id, "month": selected_month,
            })
        if report == "tally":
            payload, media_type, basename = tally_xml(rows, client_ledgers=client_ledgers), "application/xml", "tally-purchases.xml"
        elif report == "register-csv":
            payload, media_type, basename = register_csv(monthly_register(rows)), "text/csv", "monthly-register.csv"
        else:
            payload, media_type, basename = purchase_csv(rows), "text/csv", "approved-invoices.csv"
    except ValueError as exc:
        return render_dashboard(request, client_id, year_id, month, str(exc), 400)
    filename = f"client-{client_id}-fy-{year_id}-{selected_month or 'all'}-{basename}"
    if media_type == "text/csv":
        payload = payload.encode("utf-8-sig")
    return Response(payload, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    })

