# Test Report — GST Invoice Inbox v1.0.0

## Automated Unit & Integration Tests (`unittest`)

Command:
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

- **Total tests run**: 78
- **Passed**: 76
- **Failed**: 1 (`test_scanned_pdf_and_photo_uploads` in `tests/test_inbox.py`: `002-clean-scan.pdf` passed 12/12 under Tesseract 5.4.0, while `003-clean.jpg` read `27FICPNo0123Q1Z1` instead of `27FICPN0123Q1Z1` due to serif `o`/`0` glyph confusion; ambiguous GSTIN characters are intentionally not auto-rewritten)
- **Skipped**: 1 (`test_windows_ocr_preserves_source_and_sends_uncertain_values_to_review` — skipped unless `OCR_ENGINE=windows` is set)
- **Execution time**: 40.359s

When run explicitly with `OCR_ENGINE=windows`:
```powershell
$env:OCR_ENGINE="windows"; .\.venv\Scripts\python.exe -m unittest tests.test_inbox.WebTests.test_windows_ocr_preserves_source_and_sends_uncertain_values_to_review -v
```
- **Result**: 1 ran, **1 passed** (16.015s).

### Coverage by Module
- [tests/test_inbox.py](tests/test_inbox.py): GSTIN checksum, all 18 validation codes, strict `Invoice` schema, duplicate scoping, manifest PDF field checks, mocked LLM HTTP/schema failures, unreadable PDFs.
- [tests/test_phase1_extraction.py](tests/test_phase1_extraction.py): Explicit `"0.00"` tax preservation, nullable `DraftInvoice` fields, `503` retry + HTTP status error reporting, `gemini_vision` mocked PDF/image/timeout/truncated-image guards, review screen uncertain-field highlighting & audit logging, `RapidOCR` engine selection & row reconstruction, `sample`-mode header + nested line-item partial-draft recovery, and `003-clean.jpg` ambiguous GSTIN preservation without silent rewriting.
- [tests/test_phase2_reconcile.py](tests/test_phase2_reconcile.py): GSTR-2B JSON validation, wrong GSTIN / unsupported `typ` rejection, all 4 outcomes + `manual_review` on duplicates, repeated imports, cross-client isolation, scoped CSV export.
- [tests/test_phase3_admin.py](tests/test_phase3_admin.py): `403` enforcement for non-admin staff, client/GSTIN/Tally ledger management, financial years, staff access updates, `admin_audit_history`, `/health` readiness check.
- [tests/test_phase4_rbac.py](tests/test_phase4_rbac.py): 4-role RBAC (`admin`, `manager`, `employee`, `viewer`), viewer read-only enforcement, employee `submit` -> manager `return` -> `approve` -> `reopen` lifecycle, forced first-login password change (`/profile`), account deactivation, and last-admin protection.
- [tests/test_phase5_jobs_and_workflows.py](tests/test_phase5_jobs_and_workflows.py): Background batch upload jobs (`/upload/batch/async`, `/jobs/{job_id}`), per-batch duplicate hash skipping, cross-client job isolation, GSTR-2B mismatch explanation & resolution history, supplier analytics, searchable admin audit log, and concurrent approval conflict handling.
- [tests/test_review.py](tests/test_review.py): Side-by-side review, revision conflict (`409`), approval locking, concurrent duplicate approval guard, dashboard filters.
- [tests/test_exports.py](tests/test_exports.py): CSV formula-injection protection, monthly register reconciliation, Tally XML envelope & XSD-compatible ledger balancing.
- [tests/test_staff_access.py](tests/test_staff_access.py) & [tests/test_upload_checks.py](tests/test_upload_checks.py): PBKDF2 login/logout, CSRF, rate limiting, client isolation, upload size/signature limits.

## Live Browser Verification (Chrome DevTools)

Verified against `http://127.0.0.1:8000/` in live Google Chrome:
- `/` (Upload): Active extraction mode badge (`model · gemini-3.5-flash-lite`), client/year selectors, upload form — **0 console errors**.
- `/login`, `/profile`, `/help`, `/dashboard`, `/`, `/reconcile?run_id=1`, `/admin`, `/exports/register?client_id=1&year_id=2`, and `/invoices/1/review` verified in live Chrome across `375x812` (mobile, `scrollWidth === innerWidth === 375`), `768x1024` (tablet), and `1440x900` (desktop) with **0 console errors**, working Show/Hide password toggle, and verified Tab keyboard navigation.

## Clean-Directory E2E Acceptance Test (Extracted Release ZIP)
- Verified `release/gst-invoice-inbox-v1.0.0.zip` extracted to an isolated temporary directory (`53.24s`): `/health`, employee login, text PDF upload, RapidOCR JPEG upload, RapidOCR scanned PDF upload, async batch upload, review submission, manager approval, CSV export, Tally XML export (`ET.fromstring`), monthly purchase register, GSTR-2B reconciliation, cross-client isolation (`404`), and persistence across server restart.

## Remaining Limitations / Unverified Environments
- **Docker build/run**: `Dockerfile`, `docker-compose.yml`, `.dockerignore`, and `scripts/docker_entrypoint.py` were created, but `docker compose build` could not run on this machine because the Docker Desktop daemon (`dockerDesktopLinuxEngine`) was not running.
- **Tesseract OCR (host Windows)**: Installed Tesseract 5.4.0 (`UB-Mannheim.TesseractOCR` via `winget`), benchmarked (`82.0%` JPEG, `100.0%` Image-only PDF in `41s`), and verified `002-clean-scan.pdf` 12/12; `003-clean.jpg` flagged `27FICPNo0123Q1Z1` for human review.
- **Live TallyPrime import**: XML structure and ledger balance are tested; live TallyPrime import remains unverified.
