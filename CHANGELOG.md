# Changelog

## Version 1.0.0

- Added single and batch uploads for synthetic PDF and image invoices, with a result for each file.
- Added PDF text extraction, configurable Tesseract OCR, model extraction, and GST validation with specific error messages.
- Added an invoice review queue with source previews, field edits, approval, and audit history.
- Added staff sign-in, client-level permissions, and approved purchase exports in CSV and Tally XML with a monthly register.
- Added Windows setup, sample files, automated tests, and a field-level extraction benchmark.
- Added GSTR-2B JSON reconciliation (`/reconcile`) with `Matched`, `Amount/Tax Mismatch`, `Missing in Books`, `Missing in 2B`, and `Manual Review` outcomes plus CSV export.
- Added server-enforced Admin UI (`/admin`) for clients, client GSTINs, per-client Tally ledger mappings, financial years, staff assignments, and admin audit history.
- Added `DraftInvoice` nullable extraction, `gemini_vision` support, transient HTTP `429`/`502`/`503`/`504` retries, OCR image upscaling/sharpening, `Recalculate totals` helper, `/health` endpoint, styled 403/404 error pages, and Docker Compose packaging (`Dockerfile`, `docker-compose.yml`, `.dockerignore`, `scripts/docker_entrypoint.py`).
- Added background batch upload jobs (`/upload/batch/async`, `/jobs/{job_id}`), GSTR-2B per-field mismatch explanations and resolution tracking, supplier-wise analytics on the purchase register, dashboard pending-approval/review notifications, and searchable admin audit history.
- Added CPU `RapidOCR` (`rapidocr-onnxruntime`, Apache-2.0) with reading-order row reconstruction (57.1% JPEG field accuracy) as the zero-binary fallback in `OCR_ENGINE=auto` behind **Tesseract OCR** (82.0% JPEG / 100.0% image-PDF field accuracy on Tesseract 5.4.0), plus `sample`-mode partial draft recovery for single-field OCR noise.
- Added `Failed uploads` and `Monthly approved totals` panels to `/dashboard`, and added `libglib2.0-0 libgl1` to `Dockerfile` for OpenCV/RapidOCR container support.
- Polished SaaS UI/UX across navigation, dashboard, upload, review, reports, and reconciliation: role-scoped sidebar (`Dashboard`, `Inbox`, `Upload`, `Review Queue`, `Reconciliation`, `Reports`, `Admin`, `Profile`, `Help`), clickable dashboard status cards, drag-and-drop upload zone with file previews and progress indicator, review image zoom (`60%–220%`) + grouped fields + sticky actions, `₹` INR formatting, and reconciliation filter counts.
