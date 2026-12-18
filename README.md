# GST Invoice Inbox for CA Firms

Cehpoint internship project, Days 1 to 5, release 1.0.0. This is a local FastAPI app with server-rendered HTML and SQLite. Use the generated synthetic invoices for all uploads.

## Windows PowerShell setup

Open this folder in VS Code and choose **Terminal > New Terminal**. Python 3.10 or newer is required. Run the installer from PowerShell.

```powershell
.\scripts\setup.ps1
```

The installer creates the virtual environment, installs dependencies, initializes the SQLite database and sample clients, and generates missing sample invoices. On the first run, it prompts for a password of at least 12 characters for the local `admin` account. The account can access both synthetic clients. Sign in with the password you choose. Use an interactive terminal for this prompt.

The Windows x64 release includes offline wheels for 64-bit Python 3.10. The installer uses them automatically on that Python version. With other compatible Python versions, the installer uses the package index. If you keep wheels elsewhere, pass the directory explicitly.

```powershell
.\scripts\setup.ps1 -Wheelhouse .\wheels
```

Launch and open [the app](http://127.0.0.1:8000/).

```powershell
.\scripts\start.ps1
```

To install and launch with one command, run this from an interactive PowerShell terminal. Keep the terminal open while using the app.

```powershell
.\scripts\setup.ps1 -Start
```

The launcher checks the database configured by `GST_DB_PATH`. If it reports that no staff account exists, run setup with the same database configuration so that you can choose the first admin password. For a port conflict, select another port with `.\scripts\start.ps1 -Port 8001` and open [port 8001](http://127.0.0.1:8001/).

The generator writes `samples/manifest.json`, 150 selectable-text PDFs, 150 photo-style JPEGs, and one scanned PDF. The 150 records cover 110 clean invoices and 10 cases each of bad checksums, wrong tax splits, incorrect totals, and duplicates. Each manifest entry includes both file names, the case label, expected fields, and expected validation codes. Duplicate entries 141–150 repeat the identities of entries 001–010. Use the manifest order and a fresh database when checking the complete set.

### OCR on Windows

In `OCR_ENGINE=auto` mode (the default), the app uses **Tesseract OCR** first (best measured accuracy and speed when installed), then falls back to **RapidOCR** (`rapidocr-onnxruntime` CPU ONNX, Apache-2.0), and then **Windows OCR** with an installed English language pack. Set `OCR_ENGINE` to `tesseract`, `rapidocr`, or `windows` in `.env` to force a specific engine. Scans with uncertain characters go to review with the source file, raw recognized text, and any parsed fields.

To install Tesseract, use the Windows installer linked from the [Tesseract downloads page](https://tesseract-ocr.github.io/tessdoc/Downloads.html). Include English language data and use the installation folder in the commands below. If you installed it elsewhere, edit the path in both PowerShell and `.env`.

```powershell
$env:TESSERACT_CMD = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
& $env:TESSERACT_CMD --version
& $env:TESSERACT_CMD --list-langs
```

Confirm that the language list contains `eng`. To keep the path across new terminals, add this line to `.env`.

```dotenv
TESSERACT_CMD=C:/Program Files/Tesseract-OCR/tesseract.exe
```

### Select a structured extraction mode

The default `EXTRACTION_MODE=sample` parses the synthetic fixture layout locally. It needs no model or key. The PDF and OCR stages both feed extracted text to the selected mode.

For a real local model, install [Ollama for Windows](https://ollama.com/download/windows), start the Ollama app, and run these commands. The model download needs internet access and local disk space.

```powershell
ollama pull qwen2.5:7b
ollama list
notepad .env
```

Set these values in `.env`, save it, and launch or restart the app.

```dotenv
EXTRACTION_MODE=model
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=qwen2.5:7b
```

The model adapter calls `/chat/completions` and requests JSON. For a hosted [OpenAI-compatible endpoint](https://docs.ollama.com/api/openai-compatibility), use the provider's base URL and a model that supports JSON object responses. Set the API key in a private environment variable or in local `.env`. This prompts without echoing the key.

```powershell
$gstModelKey = Read-Host 'LLM API key' -AsSecureString
$env:LLM_API_KEY = [System.Net.NetworkCredential]::new('', $gstModelKey).Password
Remove-Variable gstModelKey
```

In hosted model mode, the app sends extracted invoice text to the configured endpoint. The strict Pydantic schema rejects extra fields, missing required fields, invalid ISO dates, and JSON numbers used for decimal fields. Schema messages include the affected field. The original text and uploaded bytes remain in SQLite. A schema failure creates a review result and preserves the source upload.

## Launch and exercise the upload

```powershell
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) and sign in. Select **Synthetic Client A** and **2026–27**. For these expected results, use sample mode and upload each file once into a fresh database.

| Upload | Expected reading method | Expected result |
| --- | --- | --- |
| `samples/001-clean.pdf` | PDF text | INV-0001, taxable 202.46, CGST 18.22, SGST 18.22, IGST 0.00, grand total 238.90 |
| `samples/002-clean-scan.pdf` | Tesseract OCR | INV-0002 and validation passed |
| `samples/003-clean.jpg` | Tesseract OCR | INV-0003 and validation passed |
| `samples/111-bad-checksum.pdf` | PDF text | Review needed with GSTIN_CHECKSUM |
| `samples/121-wrong-tax-split.pdf` | PDF text | Review needed with line and invoice tax-split messages |
| `samples/131-incorrect-total.pdf` | PDF text | Review needed with GRAND_TOTAL |
| `samples/141-duplicate.pdf` | PDF text | DUPLICATE after 001 in the same client and year |

For the boundary check, upload 001 under **Synthetic Client B / 2026–27** and **Synthetic Client A / 2025–26**. Each first upload in those scopes should pass. The year selector scopes filing and duplicate checks independently of the invoice date. For another clean run, stop Uvicorn with **Ctrl+C** and set `$env:GST_DB_PATH = 'storage/second-demo.sqlite3'` before restarting.

The app reads selectable text per page and uses the configured OCR engine for PDF pages with no selectable text. Uploaded PNG and JPEG files go directly to OCR. Unreadable and encrypted files get a review result with a readable error. Each file can contain one invoice across at most 10 PDF pages. Open **Upload several invoices** to upload up to five files for one client and financial year. The batch result gives a separate link for each accepted invoice and explains any rejected files.

## Run automated tests

```powershell
& .\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests check all business validation rules, malformed schema inputs, duplicate scope, audit writes, all PDF fields against the manifest, and upload results. The model test exercises the HTTP interface with a mocked JSON response and deliberately removes a required field on a second response. For a complete verification, check that the PDF and web suites run and that the Tesseract test passes. To assess a real model, select model mode and compare its displayed fields with the same manifest entries.

## Validation assumptions

- The prototype covers domestic, positive sale invoices in INR using an explicit GST rate per line, a supplier state code, and a supported place-of-supply code and name. It checks GSTIN structure, the base-36 checksum and the state prefix. GSTIN ownership and active registration would require a registry check.
- For routine domestic supplies, matching supplier and place-of-supply codes use equal CGST and SGST, otherwise the app expects IGST. The supported state list uses one canonical name per code. Special cases such as SEZ, exports, UTGST treatment, cess and credit notes are beyond this prototype. See the [GST invoice registration portal tax checks](https://einvoice6.gst.gov.in/content/kb/troubleshooting-common-errors/).
- Line taxable value is quantity × unit price rounded half up to two decimals. Each applicable tax component rounds independently to two decimals. Line total is taxable plus the three reported tax components. Each invoice component must equal its sum across lines, and the grand total adds the reported round-off. Round-off may be zero or the difference to the nearest whole rupee using half-up rounding. Amounts use `Decimal` and exact paise comparisons.
- A duplicate matches client, financial year, normalized supplier GSTIN and normalized invoice number. GSTIN normalization removes whitespace and folds case. Invoice number normalization trims surrounding whitespace and folds case while preserving slashes and hyphens. The later upload remains available with a review flag and a reference to the earlier upload.
- SQLite stores the file, raw text, invoice, line items, issue messages, and an upload and processing audit entry. Uploads missing usable structured data retain the source document and issue messages.

## Day 3 review and exports

1. Launch the app with the command above. Use sample mode and select **Synthetic Client A** and **2026-27**.
2. Upload `samples/131-incorrect-total.pdf`. The result flags `GRAND_TOTAL`. Click **Review and approve invoice** to open the source document beside the editable values.
3. Change **Grand Total** from `546.70` to `545.70`. Click **Save and recheck**, then **Approve invoice**. Use a fresh database if this sample identity has already been uploaded.
4. Open **Dashboard**. Select the same client and year. The invoice appears as **Approved**. Filter the export to `2026-08` to download the invoice CSV or Tally XML, see the monthly purchase register, or download its CSV. With this one approved invoice, the August grand total is `545.70`.
5. Compare the register with the invoice CSV. Both use approved records in the selected client and year and the invoice date to group months. Pending or invalid invoices stay out of the exports.

Scanned uploads and failed extractions also enter the dashboard. If the extracted structure is missing, fill in the header and line items from the source file. Drafts use a revision check to prevent old forms from overwriting newer edits. Approving locks the invoice values and writes an audit entry. The authenticated app runs locally on `127.0.0.1`.

### Tally purchase voucher configuration

The export uses the [Tally accounting voucher XML format](https://help.tallysolutions.com/sample-xml/) for purchase postings. Use a Tally company with the required ledgers already created. The default ledger names are `Purchase`, `Input CGST`, `Input SGST`, `Input IGST`, and `Round Off`. A supplier ledger defaults to the normalized supplier GSTIN. To map alternate company ledger names, set these variables in `.env` and restart the server.

```dotenv
TALLY_SUPPLIER_LEDGERS='{"27FICPN0123Q1Z1":"Synthetic Supplier"}'
TALLY_PURCHASE_LEDGER=Purchase
TALLY_CGST_LEDGER=Input CGST
TALLY_SGST_LEDGER=Input SGST
TALLY_IGST_LEDGER=Input IGST
TALLY_ROUNDING_LEDGER=Round Off
```

Tally assigns voucher numbers according to the target company's numbering settings. The supplier's invoice number goes in the reference field. The export contains accounting postings with separate tax components. The automated suite checks the XML structure and that postings balance. Live TallyPrime import still needs verification.

## Day 4 Staff Access and Audit History

The setup account can see both sample clients. Use the staff management command to give another staff account access to only one client. Client 1 is Synthetic Client A and client 2 is Synthetic Client B.

```powershell
& .\.venv\Scripts\python.exe -m scripts.manage_staff reviewer-a --clients 1
```

Use `--replace` with the same command to reset a password or revise client assignments. Resetting an account ends its existing sessions. Sign out before switching staff accounts in the same browser.

Client access applies to the upload form, dashboard, source previews, review pages and exports. Review **Audit history** to see the staff account, UTC timestamp, action, and changed fields. Invoices created before staff accounts have their original audit entries preserved and labeled `legacy`.

The upload form accepts PDF, PNG, and JPEG up to 10 MiB. The app compares the file signature with its extension and limits PDF pages and decoded image size during reading.

## Verify the Day 4 Build

```powershell
& .\.venv\Scripts\python.exe -m unittest discover -s tests -v
& .\.venv\Scripts\python.exe -m scripts.measure_accuracy --output EXTRACTION_ACCURACY.md
```

- A live local Uvicorn run verified sign-in, client isolation, PDF upload, a validation error, an approved correction, staff attribution in audit history, all four export routes, and sign-out.
- Thirty-four tests passed. Windows OCR was exercised with scans and photographs. The Tesseract test requires its executable. The synthetic sample parser matched all 3,150 expected field values across 150 selectable-text PDFs. See [EXTRACTION_ACCURACY.md](EXTRACTION_ACCURACY.md) for field-level results.
- The PowerShell installer ran in a fresh scratch workspace using the local wheel cache and shared Python packages. It generated the synthetic files and initialized SQLite. A second run preserved the existing samples and settings. Initial account creation was checked with a simulated password prompt.
- Live Tesseract OCR, a real model run, and import into a live TallyPrime company still need verification.

## Troubleshooting and Removal

| Symptom | What to do |
| --- | --- |
| PowerShell cannot find Python | Install Python 3.10 or newer, reopen the terminal, and run setup from the folder that contains this README. |
| Browser cannot connect | Leave the PowerShell window running. Open the loopback address printed by the launcher. If port 8000 is busy, run the launcher with the Port option set to 8001. |
| Sign-in fails | Use the password set during installation. An operator with access to the local project can reset staff access with the staff management command above. |
| A scan needs review | Confirm English Tesseract language data is installed and configure TESSERACT_CMD. You can also open the source and enter the missing fields in the review form. |
| Tally reports a missing ledger | Configure the matching existing company ledger names in the environment file and restart the app before exporting. |

Press **Ctrl+C** in the server terminal to stop it. Keep a backup of the SQLite file if you need the invoice history. The project keeps its Python environment and generated data inside its folder by default. Remove the extracted folder when you no longer need the app or the stored data. If you configured a separate database path, manage that file separately.

The release includes the app's [purchase export XSD](schemas/tally_purchase_export.xsd). A two-invoice batch passed this schema and ledger balance validation. The schema describes the XML emitted by this app. A live TallyPrime import is a separate verification step.

## Docker Setup (Alternative to Windows PowerShell)

Build and start the containerized app (includes Python 3.10, `tesseract-ocr`, and `tesseract-ocr-eng`):

```powershell
copy .env.example .env   # optional; edit to add LLM/Gemini keys
docker compose up --build
```

Create the initial administrator account (unless `ADMIN_USERNAME` and `ADMIN_PASSWORD` were set in `.env` on first boot):

```powershell
docker compose exec app python -m scripts.manage_staff admin --clients 1 2 --admin
```

Stop or restart the container:

```powershell
docker compose down
docker compose restart
```

Health check endpoint: `GET http://127.0.0.1:8000/health` returns `{"status":"ok","database":"ready"}`.

## Backup and Restoration

All invoices, reviews, audit logs, staff accounts, and reconciliation runs live in the SQLite database (`storage/inbox.sqlite3` or `GST_DB_PATH`).

- **Backup**: Stop the server (or container) and copy `storage/inbox.sqlite3` to a safe backup location.
- **Restore**: Stop the server, replace `storage/inbox.sqlite3` with your backup file, and restart.

## Additional Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — System architecture, database schema, and security model
- [TEST_REPORT.md](TEST_REPORT.md) — Automated test suite, OCR, and browser verification results
- [EXTRACTION_ACCURACY.md](EXTRACTION_ACCURACY.md) — Field-level accuracy benchmark across 150 synthetic invoices
- [DEMO_SCRIPT.md](DEMO_SCRIPT.md) — 5-minute walkthrough and narration script
- [RELEASE_NOTES.md](RELEASE_NOTES.md) — Release notes for `v1.0.0`
- [FINAL_SUBMISSION_CHECKLIST.md](FINAL_SUBMISSION_CHECKLIST.md) — Pre-submission verification checklist

## Gemini Vision, GSTR-2B Reconciliation, and Admin UI

### Gemini Vision extraction (optional)

Set `EXTRACTION_MODE=gemini_vision` and `GEMINI_API_KEY` in `.env` (see `.env.example`) to send PDFs and invoice images directly to Gemini (`GEMINI_MODEL=gemini-3.5-flash-lite` by default). Explicit zero tax amounts are preserved as `"0.00"`, while missing or illegible fields stay blank in a draft for staff review rather than being silently converted to zero. The extraction method and any uncertain fields are shown on the review screen.

### GSTR-2B reconciliation demo

1. Sign in as `admin` (or a staff account assigned to **Synthetic Client A**, GSTIN `27AABCS1429B1ZU`).
2. Upload and approve `samples/001-clean.pdf` (`INV-0001`), `samples/002-clean.pdf` (`INV-0002`), and `samples/003-clean.pdf` (`INV-0003`) under **Synthetic Client A** / **2026–27** (each invoice is dated in `2026-04`).
3. Open **Reconcile 2B** in the top navigation. Select **Synthetic Client A**, **2026–27**, statement period `2026-04`, and upload `samples/gstr2b-sample.json`.
4. The reconciliation run displays all four outcomes (`INV-0001` **Matched**, `INV-0002` **Amount/Tax Mismatch**, `INV-0999` **Missing in Books**, `INV-0003` **Missing in 2B**), book vs. portal amounts, differences, links to the source invoices, and a **Download reconciliation CSV** link.

### Admin UI

Accounts granted the administrator role during first-time setup or with `--admin` can open **Admin** in the top navigation to manage clients and client GSTINs, per-client Tally ledger mappings, financial years, staff client assignments, and review the admin audit log. Standard staff accounts receive `403 Forbidden` on `/admin` routes.

For a database created before the admin role was added, a local operator can grant the role with the staff management command and the existing client's IDs. The following example resets the password for the existing demo account and assigns both sample clients.

```powershell
& .\.venv\Scripts\python.exe -m scripts.manage_staff admin --clients 1 2 --replace --admin
```

Gemini requires its own GEMINI_API_KEY. Model requests connect directly to the configured endpoint. GSTR-2B import accepts the statement period as rtnprd or fp and rejects a period outside the selected financial year.
