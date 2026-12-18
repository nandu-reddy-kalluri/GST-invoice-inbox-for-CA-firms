# Architecture — GST Invoice Inbox for CA Firms

## Overview

A single-service FastAPI web application with server-rendered Jinja2 HTML templates and SQLite persistence, designed for local or single-container CA firm deployment.

```mermaid
flowchart LR
    User["CA Staff / Admin Browser"] --> Auth["Auth & CSRF Middleware (app/auth.py)"]
    Auth --> Routes["FastAPI Routes (main, day3_routes, reconcile_routes, admin_routes)"]
    Routes --> Extract["Extraction Engine (app/extraction.py): pypdf / OCR / LLM / Gemini Vision"]
    Extract --> Validate["GST Validator (app/validation.py): Decimal & Checksum Rules"]
    Routes --> DB[("SQLite (storage/inbox.sqlite3)")]
    Routes --> Exports["Exports (app/exports.py): CSV, Register, Tally XML"]
    Routes --> Recon["GSTR-2B Reconciler (app/reconciliation.py)"]
```

## Key Components
- **Web & Auth (`app/auth.py`, `app/main.py`)**: Session cookies scoped per port, PBKDF2-HMAC-SHA256 (`600,000` rounds), CSRF tokens, login rate limiting, `require_client()` isolation, and `require_admin()` role enforcement. `/health` provides an unauthenticated DB readiness check.
- **Extraction (`app/extraction.py`, `app/schema.py`, `app/windows_ocr.py`)**:
  - `sample`: Deterministic parser for synthetic invoices.
  - `model`: OpenAI-compatible `/chat/completions` JSON extraction with `429`/`502`/`503`/`504` retries and `DraftInvoice` nullable fields.
  - `gemini_vision`: Direct PDF/image extraction via Gemini `generateContent`.
  - OCR preprocessing (`_preprocess_for_ocr`): Grayscale, 2x Lanczos upscaling for smaller images, autocontrast, and sharpening.
- **Storage (`app/db.py`)**: 15 tables covering clients (with GSTIN & per-client Tally ledger JSON), financial years, documents (source BLOB, extracted text, draft JSON, uncertain fields), invoices & lines, validation results, review revisions, document & admin audit logs, and GSTR-2B reconciliation runs/items.
- **Exports & Reconciliation (`app/exports.py`, `app/reconciliation.py`)**: Formula-safe CSVs, monthly purchase register with supplier analytics, XSD-compatible Tally purchase vouchers, and GSTR-2B JSON matching with per-field mismatch explanations and resolution tracking.
- **Database Readiness**: SQLite (`BEGIN IMMEDIATE`, `PRAGMA table_info`, `ON CONFLICT DO UPDATE`) is retained for zero-dependency single-firm deployment; migrating to PostgreSQL is evaluated as a future multi-node step that would require replacing SQLite-specific DDL/locking queries.
