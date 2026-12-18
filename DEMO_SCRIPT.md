# 5-Minute Demo Script — GST Invoice Inbox v1.0.0

## 1. Setup & Startup (0:00 – 0:45)
- Show the project folder and `.env.example`.
- Run `.\scripts\start.ps1` (or `docker compose up --build` when Docker Desktop is running).
- Open `http://127.0.0.1:8000/health` to show `{"status":"ok","database":"ready"}`.

## 2. Sign In & Dashboard (0:45 – 1:15)
- Open `http://127.0.0.1:8000/login` and sign in as `admin`.
- Show **Dashboard**: client selector (`Synthetic Client A`), financial year (`2026–27`), status counts, search/status filters, and export buttons.

## 3. Upload, Validation & OCR (1:15 – 2:15)
- Open **Upload** (`/`) and note the active extraction mode badge.
- Upload `samples/001-clean.pdf` → show extracted fields and `Validation passed`.
- Upload `samples/131-incorrect-total.pdf` (or `samples/111-bad-checksum.pdf`) → show `Review needed` with exact rule code (`GRAND_TOTAL` / `GSTIN_CHECKSUM`).
- Optionally upload `samples/001-clean.jpg` to show OCR extraction + source preservation.

## 4. Side-by-Side Review, Edit & Approval (2:15 – 3:15)
- Open **Review and approve invoice** on `samples/131-incorrect-total.pdf`.
- Show original PDF preview beside editable fields, extraction method, and `Audit history`.
- Click **Recalculate totals** (or fix Grand Total `546.70` → `545.70`), click **Save and recheck**, then **Approve invoice**.
- Show the locked status and the new `Approved` audit row with before/after values and actor.

## 5. Exports & GSTR-2B Reconciliation (3:15 – 4:15)
- On **Dashboard**, click **Download invoice CSV**, **Download Tally XML**, and **View purchase register** (show totals matching).
- Open **Reconcile 2B** (`/reconcile`), select **Synthetic Client A**, **2026–27**, period `2026-04`, and upload `samples/gstr2b-sample.json`.
- Show `Matched`, `Amount/Tax Mismatch`, `Missing in Books`, and `Missing in 2B`, test the outcome filter buttons, and download the reconciliation CSV.

## 6. Admin, Isolation & Tests (4:15 – 5:00)
- Open **Admin** (`/admin`) to show client GSTINs, per-client Tally ledger mappings, financial years, staff client assignments, and `Admin audit log`.
- In terminal, show `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` (**57 passed, 2 skipped** on host) and `EXTRACTION_ACCURACY.md` (**100.0%** on 150 selectable-text PDFs).
