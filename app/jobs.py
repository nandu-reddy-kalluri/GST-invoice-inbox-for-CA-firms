"""Background batch upload job runner and status routes."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .auth import audit_actor, require_client, require_csrf, require_permission
from .db import connect, persist
from .extraction import extract_upload
from .upload_checks import MAX_BATCH_FILES, UploadRejected, read_upload

router = APIRouter()
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gst-batch")


def recover_interrupted_jobs() -> int:
    """Mark jobs left in queued/running state after a server restart as failed."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """UPDATE upload_job_items
               SET status='failed',
                   error_message='Server restarted before this file finished processing. Re-upload to retry.'
               WHERE status IN ('queued','processing')
                 AND job_id IN (SELECT id FROM upload_jobs WHERE status IN ('queued','running'))"""
        )
        updated = db.execute(
            """UPDATE upload_jobs
               SET status='completed_with_errors',
                   failed_files=(SELECT COUNT(*) FROM upload_job_items WHERE job_id=upload_jobs.id AND status='failed'),
                   finished_at=CURRENT_TIMESTAMP
               WHERE status IN ('queued','running')"""
        ).rowcount
    return updated


def _process_job(job_id: int, client_id: int, year_id: int, actor: str, items: list[dict]) -> None:
    with connect() as db:
        db.execute("UPDATE upload_jobs SET status='running' WHERE id=?", (job_id,))

    seen_hashes: set[str] = set()
    completed = 0
    failed = 0
    for item in items:
        item_id = item["id"]
        if item.get("pre_error"):
            failed += 1
            with connect() as db:
                db.execute(
                    "UPDATE upload_job_items SET status='failed', error_message=? WHERE id=?",
                    (item["pre_error"], item_id),
                )
                db.execute("UPDATE upload_jobs SET failed_files=? WHERE id=?", (failed, job_id))
            continue

        file_hash = item["sha256"]
        if file_hash in seen_hashes:
            failed += 1
            with connect() as db:
                db.execute(
                    "UPDATE upload_job_items SET status='failed', error_message=? WHERE id=?",
                    ("Duplicate file skipped within this batch job.", item_id),
                )
                db.execute("UPDATE upload_jobs SET failed_files=? WHERE id=?", (failed, job_id))
            continue
        seen_hashes.add(file_hash)

        with connect() as db:
            db.execute("UPDATE upload_job_items SET status='processing' WHERE id=?", (item_id,))
        try:
            original, method, invoice, errors, mode, draft_data, uncertain_fields = extract_upload(
                item["data"], item["suffix"],
            )
            document_id = persist(
                client_id, year_id, item["filename"], item["data"], original, method, mode,
                invoice, errors, actor=actor, draft_data=draft_data, uncertain_fields=uncertain_fields,
            )
            completed += 1
            with connect() as db:
                db.execute(
                    "UPDATE upload_job_items SET status='done', document_id=? WHERE id=?",
                    (document_id, item_id),
                )
                db.execute("UPDATE upload_jobs SET completed_files=? WHERE id=?", (completed, job_id))
        except Exception as exc:
            failed += 1
            with connect() as db:
                db.execute(
                    "UPDATE upload_job_items SET status='failed', error_message=? WHERE id=?",
                    (f"Processing error: {type(exc).__name__}", item_id),
                )
                db.execute("UPDATE upload_jobs SET failed_files=? WHERE id=?", (failed, job_id))

    final_status = "completed_with_errors" if failed else "completed"
    with connect() as db:
        db.execute(
            "UPDATE upload_jobs SET status=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (final_status, job_id),
        )


def start_batch_job(client_id: int, year_id: int, actor: str, files: list[UploadFile]) -> int:
    prepared: list[dict] = []
    for file in files:
        try:
            filename, suffix, data = read_upload(file.filename, file.file)
            prepared.append({
                "filename": filename,
                "suffix": suffix,
                "data": data,
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        except UploadRejected as exc:
            raw_name = Path((file.filename or "Unnamed file").replace("\\", "/")).name[:240]
            prepared.append({"filename": raw_name, "pre_error": str(exc), "sha256": ""})

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job_id = db.execute(
            "INSERT INTO upload_jobs(client_id,year_id,actor,status,total_files) VALUES (?,?,?,'queued',?)",
            (client_id, year_id, actor, len(prepared)),
        ).lastrowid
        for entry in prepared:
            entry["id"] = db.execute(
                "INSERT INTO upload_job_items(job_id,filename,file_sha256,status) VALUES (?,?,?,'queued')",
                (job_id, entry["filename"], entry["sha256"]),
            ).lastrowid

    _EXECUTOR.submit(_process_job, job_id, client_id, year_id, actor, prepared)
    return job_id


def _load_job(request: Request, job_id: int):
    require_permission(request, "invoices.view")
    with connect() as db:
        job = db.execute(
            """SELECT j.*, c.name AS client_name, y.label AS year_label
               FROM upload_jobs j
               JOIN clients c ON c.id=j.client_id
               JOIN financial_years y ON y.id=j.year_id
               WHERE j.id=?""",
            (job_id,),
        ).fetchone()
        if job is None:
            raise HTTPException(404, "Batch job not found.")
        require_client(request, job["client_id"])
        items = db.execute(
            "SELECT id, filename, status, document_id, error_message FROM upload_job_items WHERE job_id=? ORDER BY id",
            (job_id,),
        ).fetchall()
    return dict(job), [dict(row) for row in items]


@router.post("/upload/batch/async")
def upload_batch_async(
    request: Request,
    client_id: int = Form(),
    year_id: int = Form(),
    files: list[UploadFile] = File(),
    csrf_token: str = Form(""),
):
    require_csrf(request, csrf_token)
    require_permission(request, "invoices.upload")
    require_client(request, client_id)
    with connect() as db:
        if db.execute("SELECT 1 FROM financial_years WHERE id=?", (year_id,)).fetchone() is None:
            raise HTTPException(400, "Select a listed client and financial year.")
    if not 1 <= len(files) <= MAX_BATCH_FILES:
        raise HTTPException(400, f"Choose between one and {MAX_BATCH_FILES} invoices.")
    job_id = start_batch_job(client_id, year_id, audit_actor(request), files)
    return RedirectResponse(request.url_for("job_page", job_id=job_id), status_code=303)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: int):
    job, items = _load_job(request, job_id)
    return request.app.state.templates.TemplateResponse(
        request=request, name="job.html", context={"job": job, "items": items},
    )


@router.get("/jobs/{job_id}/status")
def job_status(request: Request, job_id: int):
    job, items = _load_job(request, job_id)
    return JSONResponse({"job": job, "items": items})
