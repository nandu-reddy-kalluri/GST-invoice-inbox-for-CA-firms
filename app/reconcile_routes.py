import json
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .auth import audit_actor, require_client, require_csrf, require_permission, require_staff
from .db import connect
from .reconciliation import OUTCOME_LABELS, RESOLUTION_STATUSES, Gstr2bError, reconcile_2b, reconciliation_csv, resolve_reconciliation_item
from .upload_checks import MAX_UPLOAD_BYTES

router = APIRouter()


def _reconcile_context(request: Request, run_id: int | None = None, error: str | None = None,
                       client_id: int | None = None, year_id: int | None = None, period: str = ""):
    staff = require_staff(request)
    with connect() as db:
        clients = [
            row for row in db.execute("SELECT id, name, gstin FROM clients ORDER BY id")
            if row["id"] in staff.client_ids
        ]
        years = db.execute("SELECT id, label FROM financial_years ORDER BY id").fetchall()
        placeholders = ",".join("?" for _ in staff.client_ids) or "NULL"
        runs = db.execute(
            f"""SELECT r.*, c.name AS client_name, y.label AS year_label
                FROM reconciliation_runs r
                JOIN clients c ON c.id=r.client_id
                JOIN financial_years y ON y.id=r.year_id
                WHERE r.client_id IN ({placeholders})
                ORDER BY r.id DESC LIMIT 25""",
            tuple(staff.client_ids),
        ).fetchall()
        active_run = None
        items = []
        summary = {}
        duplicate_notice = False
        if run_id is not None:
            active_run = db.execute(
                """SELECT r.*, c.name AS client_name, y.label AS year_label
                   FROM reconciliation_runs r
                   JOIN clients c ON c.id=r.client_id
                   JOIN financial_years y ON y.id=r.year_id
                   WHERE r.id=?""",
                (run_id,),
            ).fetchone()
            if active_run is None:
                raise HTTPException(404, "Reconciliation run not found.")
            require_client(request, active_run["client_id"])
            items = db.execute(
                "SELECT * FROM reconciliation_items WHERE run_id=? ORDER BY id",
                (run_id,),
            ).fetchall()
            summary = json.loads(active_run["summary_json"])
            prior = db.execute(
                """SELECT COUNT(*) FROM reconciliation_runs
                   WHERE client_id=? AND year_id=? AND statement_period=? AND file_sha256=? AND id<?""",
                (active_run["client_id"], active_run["year_id"], active_run["statement_period"],
                 active_run["file_sha256"], active_run["id"]),
            ).fetchone()[0]
            duplicate_notice = prior > 0
    return {
        "clients": clients,
        "years": years,
        "runs": runs,
        "active_run": active_run,
        "items": items,
        "summary": summary,
        "outcome_labels": OUTCOME_LABELS,
        "resolution_statuses": RESOLUTION_STATUSES,
        "duplicate_notice": duplicate_notice,
        "error": error,
        "selected_client_id": client_id,
        "selected_year_id": year_id,
        "selected_period": period,
    }


@router.get("/reconcile", response_class=HTMLResponse)
def reconcile_page(request: Request, run_id: int | None = None):
    require_permission(request, "reports.view")
    ctx = _reconcile_context(request, run_id=run_id)
    return request.app.state.templates.TemplateResponse(request=request, name="reconcile.html", context=ctx)


@router.post("/reconcile", response_class=HTMLResponse)
def import_gstr2b(
    request: Request,
    client_id: int = Form(),
    year_id: int = Form(),
    statement_period: str = Form(""),
    file: UploadFile = File(),
    csrf_token: str = Form(""),
):
    require_csrf(request, csrf_token)
    require_permission(request, "reconcile.manage")
    require_client(request, client_id)
    filename = Path((file.filename or "gstr2b.json").replace("\\", "/")).name[:240]
    if not filename.lower().endswith(".json"):
        ctx = _reconcile_context(request, error="Upload a GSTR-2B .json file.", client_id=client_id,
                                 year_id=year_id, period=statement_period)
        return request.app.state.templates.TemplateResponse(request=request, name="reconcile.html", context=ctx, status_code=400)
    raw = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        ctx = _reconcile_context(request, error="GSTR-2B JSON file exceeds the 10 MiB upload limit.",
                                 client_id=client_id, year_id=year_id, period=statement_period)
        return request.app.state.templates.TemplateResponse(request=request, name="reconcile.html", context=ctx, status_code=413)
    try:
        run_id = reconcile_2b(
            client_id, year_id, statement_period.strip() or None, filename, raw, audit_actor(request),
        )
    except (Gstr2bError, ValueError) as exc:
        ctx = _reconcile_context(request, error=str(exc), client_id=client_id,
                                 year_id=year_id, period=statement_period)
        return request.app.state.templates.TemplateResponse(request=request, name="reconcile.html", context=ctx, status_code=422)
    target = request.url_for("reconcile_page").include_query_params(run_id=run_id)
    return RedirectResponse(url=target, status_code=303)


@router.get("/reconcile/{run_id}/export.csv")
def export_reconciliation_csv(request: Request, run_id: int):
    require_permission(request, "exports.generate")
    with connect() as db:
        run = db.execute(
            """SELECT r.*, c.name AS client_name, y.label AS year_label
               FROM reconciliation_runs r
               JOIN clients c ON c.id=r.client_id
               JOIN financial_years y ON y.id=r.year_id
               WHERE r.id=?""",
            (run_id,),
        ).fetchone()
        if run is None:
            raise HTTPException(404, "Reconciliation run not found.")
        require_client(request, run["client_id"])
        items = db.execute("SELECT * FROM reconciliation_items WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    payload = reconciliation_csv(dict(run), items).encode("utf-8")
    name = f"gstr2b-reconcile-{run['client_id']}-{run['statement_period']}-run-{run['id']}.csv"
    return Response(
        payload,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.post("/reconcile/{run_id}/items/{item_id}/resolve")
def resolve_item(
    request: Request,
    run_id: int,
    item_id: int,
    resolution_status: str = Form("resolved"),
    resolution_note: str = Form(""),
    csrf_token: str = Form(""),
):
    require_csrf(request, csrf_token)
    require_permission(request, "reconcile.manage")
    with connect() as db:
        run = db.execute("SELECT client_id FROM reconciliation_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise HTTPException(404, "Reconciliation run not found.")
        require_client(request, run["client_id"])
    try:
        resolve_reconciliation_item(run_id, item_id, resolution_status, resolution_note, audit_actor(request))
    except KeyError as exc:
        raise HTTPException(404, "Reconciliation item not found.") from exc
    except Gstr2bError as exc:
        raise HTTPException(422, str(exc)) from exc
    return RedirectResponse(request.url_for("reconcile_page").include_query_params(run_id=run_id), status_code=303)
