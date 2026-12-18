import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .admin_routes import router as admin_router
from .auth import audit_actor, init_auth, install_auth, require_client, require_csrf, require_permission, require_staff
from .day3_routes import render_review, router
from .db import connect, initialize, persist
from .extraction import extract_upload
from .jobs import recover_interrupted_jobs, router as jobs_router
from .reconcile_routes import router as reconcile_router
from .review import STATUS_SQL
from .upload_checks import MAX_BATCH_FILES, UploadBodyLimit, UploadRejected, read_upload

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("gst_inbox")
templates = Jinja2Templates(directory=str(ROOT / "templates"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize()
    init_auth()
    recover_interrupted_jobs()
    yield


app = FastAPI(title="GST Invoice Inbox for CA Firms", version="1.0.0", lifespan=lifespan)
app.state.templates = templates
app.include_router(router)
app.include_router(jobs_router)
app.include_router(reconcile_router)
app.include_router(admin_router)
app.add_middleware(UploadBodyLimit)
install_auth(app)


def form(request, error=None, status=200, client_id=None, year_id=None):
    require_permission(request, "invoices.upload")
    with connect() as db:
        staff = require_staff(request)
        clients = [row for row in db.execute("SELECT * FROM clients ORDER BY id")
                   if row["id"] in staff.client_ids]
        years = db.execute("SELECT * FROM financial_years ORDER BY id").fetchall()
    mode = os.getenv("EXTRACTION_MODE", "sample").lower()
    model_name = (
        os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite") if mode == "gemini_vision"
        else os.getenv("LLM_MODEL", "") if mode == "model" else ""
    )
    return templates.TemplateResponse(
        request=request, name="upload.html", status_code=status,
        context={"clients": clients, "years": years, "error": error,
                 "extraction_mode": mode, "model_name": model_name,
                 "selected_client_id": client_id if any(c["id"] == client_id for c in clients) else None,
                 "selected_year_id": year_id if any(y["id"] == year_id for y in years) else None},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if "text/html" in request.headers.get("accept", "") and getattr(request.state, "staff", None) is not None:
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            status_code=exc.status_code,
            context={"status_code": exc.status_code, "detail": exc.detail},
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.get("/health")
def health():
    try:
        with connect() as db:
            db.execute("SELECT 1 FROM clients LIMIT 1").fetchone()
        return {"status": "ok", "database": "ready"}
    except Exception as exc:
        logger.error("Health check failed: %s", type(exc).__name__)
        return JSONResponse({"status": "error", "database": "unavailable"}, status_code=503)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return form(request)


@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request):
    return templates.TemplateResponse(request=request, name="help.html",
                                      context={"extraction_mode": os.getenv("EXTRACTION_MODE", "sample").lower()})


@app.post("/upload", response_class=HTMLResponse)
def upload(request: Request, client_id: int = Form(), year_id: int = Form(), file: UploadFile = File(),
           csrf_token: str = Form("")):
    if not valid_upload_scope(request, client_id, year_id, csrf_token):
        return form(request, "Select a listed client and financial year.", 400, client_id, year_id)
    try:
        document_id, _ = process_upload(file, client_id, year_id, audit_actor(request))
    except UploadRejected as exc:
        return form(request, str(exc), exc.status_code, client_id, year_id)
    return RedirectResponse(url=request.url_for("invoice_page", document_id=document_id), status_code=303)


def valid_upload_scope(request, client_id, year_id, csrf_token):
    require_csrf(request, csrf_token)
    require_permission(request, "invoices.upload")
    require_client(request, client_id)
    with connect() as db:
        return db.execute("SELECT 1 FROM financial_years WHERE id=?", (year_id,)).fetchone() is not None


def process_upload(file, client_id, year_id, actor):
    filename, suffix, data = read_upload(file.filename, file.file)
    original, method, invoice, errors, mode, draft_data, uncertain_fields = extract_upload(data, suffix)
    document_id = persist(
        client_id, year_id, filename, data, original, method, mode, invoice, errors,
        actor=actor, draft_data=draft_data, uncertain_fields=uncertain_fields,
    )
    return document_id, filename


@app.post("/upload/batch", response_class=HTMLResponse)
def upload_batch(request: Request, client_id: int = Form(), year_id: int = Form(),
                 files: list[UploadFile] = File(), csrf_token: str = Form("")):
    if not valid_upload_scope(request, client_id, year_id, csrf_token):
        return form(request, "Select a listed client and financial year.", 400, client_id, year_id)
    if not 1 <= len(files) <= MAX_BATCH_FILES:
        return form(request, f"Choose between one and {MAX_BATCH_FILES} invoices.", 400, client_id, year_id)

    actor = audit_actor(request)
    results = []
    for file in files:
        try:
            document_id, filename = process_upload(file, client_id, year_id, actor)
        except UploadRejected as exc:
            results.append({"filename": Path((file.filename or "Unnamed file").replace(chr(92), "/")).name[:240],
                            "error": str(exc)})
        else:
            with connect() as db:
                status = db.execute(
                    f"""SELECT {STATUS_SQL} AS status FROM documents d
                        LEFT JOIN invoices i ON i.document_id=d.id
                        LEFT JOIN document_review r ON r.document_id=d.id WHERE d.id=?""",
                    (document_id,),
                ).fetchone()["status"]
            results.append({"filename": filename, "document_id": document_id, "status": status})
    return templates.TemplateResponse(request=request, name="batch.html",
        context={"results": results, "client_id": client_id, "year_id": year_id})


@app.get("/invoices/{document_id}", response_class=HTMLResponse)
def invoice_page(request: Request, document_id: int):
    return render_review(request, document_id)

