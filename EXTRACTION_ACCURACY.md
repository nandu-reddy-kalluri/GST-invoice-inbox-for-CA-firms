# Extraction Accuracy on Synthetic GST Invoices

Extraction mode **sample**. The benchmark uses the repository manifest and the same document reader and strict invoice schema that the app uses.
OCR engine **RapidOCR**.

| Input | Fixtures | Attempted | Schema valid | Fully matched invoices | Matched fields |
| --- | ---: | ---: | ---: | ---: | --- |
| Selectable-text PDF | 150 | 150 | 150 | 150 | 3,150/3,150 (100.0%) |
| Photo-style JPEG | 150 | 150 | 94 | 1 | 1,800/3,150 (57.1%) |
| Image-only PDF | 1 | 1 | 0 | 0 | 0/21 (0.0%) |

## Selectable-text PDF

| Section | Field | Matched | Expected |
| --- | --- | ---: | ---: |
| Invoice | invoice_number | 150 | 150 |
| Invoice | invoice_date | 150 | 150 |
| Invoice | supplier_gstin | 150 | 150 |
| Invoice | supplier_state | 150 | 150 |
| Invoice | pos_code | 150 | 150 |
| Invoice | pos_name | 150 | 150 |
| Invoice | taxable | 150 | 150 |
| Invoice | cgst | 150 | 150 |
| Invoice | sgst | 150 | 150 |
| Invoice | igst | 150 | 150 |
| Invoice | rounding | 150 | 150 |
| Invoice | grand_total | 150 | 150 |
| Line item | description | 150 | 150 |
| Line item | quantity | 150 | 150 |
| Line item | unit_price | 150 | 150 |
| Line item | tax_rate | 150 | 150 |
| Line item | taxable | 150 | 150 |
| Line item | cgst | 150 | 150 |
| Line item | sgst | 150 | 150 |
| Line item | igst | 150 | 150 |
| Line item | total | 150 | 150 |

## Photo-style JPEG

| Section | Field | Matched | Expected |
| --- | --- | ---: | ---: |
| Invoice | invoice_number | 9 | 150 |
| Invoice | invoice_date | 94 | 150 |
| Invoice | supplier_gstin | 8 | 150 |
| Invoice | supplier_state | 94 | 150 |
| Invoice | pos_code | 94 | 150 |
| Invoice | pos_name | 94 | 150 |
| Invoice | taxable | 94 | 150 |
| Invoice | cgst | 94 | 150 |
| Invoice | sgst | 94 | 150 |
| Invoice | igst | 94 | 150 |
| Invoice | rounding | 94 | 150 |
| Invoice | grand_total | 94 | 150 |
| Line item | description | 91 | 150 |
| Line item | quantity | 94 | 150 |
| Line item | unit_price | 94 | 150 |
| Line item | tax_rate | 94 | 150 |
| Line item | taxable | 94 | 150 |
| Line item | cgst | 94 | 150 |
| Line item | sgst | 94 | 150 |
| Line item | igst | 94 | 150 |
| Line item | total | 94 | 150 |

Extraction errors by code were SCHEMA 56.

## Image-only PDF

| Section | Field | Matched | Expected |
| --- | --- | ---: | ---: |
| Invoice | invoice_number | 0 | 1 |
| Invoice | invoice_date | 0 | 1 |
| Invoice | supplier_gstin | 0 | 1 |
| Invoice | supplier_state | 0 | 1 |
| Invoice | pos_code | 0 | 1 |
| Invoice | pos_name | 0 | 1 |
| Invoice | taxable | 0 | 1 |
| Invoice | cgst | 0 | 1 |
| Invoice | sgst | 0 | 1 |
| Invoice | igst | 0 | 1 |
| Invoice | rounding | 0 | 1 |
| Invoice | grand_total | 0 | 1 |
| Line item | description | 0 | 1 |
| Line item | quantity | 0 | 1 |
| Line item | unit_price | 0 | 1 |
| Line item | tax_rate | 0 | 1 |
| Line item | taxable | 0 | 1 |
| Line item | cgst | 0 | 1 |
| Line item | sgst | 0 | 1 |
| Line item | igst | 0 | 1 |
| Line item | total | 0 | 1 |

Extraction errors by code were SCHEMA 1.

## How the score is calculated

Each expected invoice header and line-item value counts once. Text fields use exact equality. Numeric fields use Decimal equality, allowing differences in trailing zeros. Line items are matched by their order in the invoice. Read and schema failures count as missed fields for every expected value on that file. A fully matched invoice also has the expected number of fields and line items.

The fixtures share one synthetic layout. The expected values include the planted invoice errors exactly as printed. The automated test suite covers invoice validation. The sample-mode result measures the built-in parser. This report records one extraction mode at a time. Use the model command below to measure a real model after configuring its endpoint and name.

## Engine Comparison & Benchmark Notes

| Engine | Text PDF | Photo-style JPEG (150) | Image-only PDF (1) | Status / Notes |
| --- | --- | --- | --- | --- |
| Windows OCR (baseline) | 3,150/3,150 (100.0%) | 404/3,150 (12.8%, 29 schema valid) | 0/21 (0.0%) | Reads `\|` separators next to digits as `1`, breaking line parsing. |
| RapidOCR (`rapidocr-onnxruntime` CPU, Apache-2.0) | 3,150/3,150 (100.0%) | 1,800/3,150 (57.1%, 94 schema valid) | 0/21 (0.0%) | Preserves `\|` separators; 408.72s total, 253.6 MB peak traced Python memory. Built-in zero-binary fallback in `OCR_ENGINE=auto`. |
| Tesseract OCR 5.4.0 | 3,150/3,150 (100.0%) | 2,584/3,150 (82.0%, 129 schema valid, 4 fully matched) | 21/21 (100.0%) | Fastest (41s) & highest measured accuracy (`129/150` invoice numbers & descriptions); default in `OCR_ENGINE=auto` when installed. |

### Why remaining JPEG / scan misses happen & how the UI handles them
- The synthetic JPEG serif font renders short `0` glyphs (`INV-0004`, `27FICPN0123Q1Z1`, `0.00`) very similarly to lowercase `o`, causing RapidOCR to occasionally read `o` instead of `0`. Per project safety rules, ambiguous characters in GSTINs and amounts are **never silently rewritten**; instead, GST validation flags invalid checksums/patterns and sends them to human review.
- In interactive uploads (`extract_upload` -> `structure_draft(..., allow_draft=True)`), single-field schema errors in `sample` mode (such as `Rounding: o.00`) null out only the failing field, add it to `uncertain_fields`, and preserve all remaining extracted fields on the review screen.

### Edge-Case OCR Checks (`RapidOCR` + `sample` mode)
- **90° rotated JPEG (`rotated_90`)**: `method=RapidOCR`, `draft=True`, `MISSING_FIELD` for unreadable fields (`7.96s`) — safely routed to human review.
- **Gaussian-blurred JPEG (`blurry`, radius 1.5)**: `method=RapidOCR`, `draft=True`, preserved 11 header fields, flagged `['rounding', 'lines']` (`6.08s`).
- **Low-contrast JPEG (`low_contrast`, factor 0.45)**: `method=RapidOCR`, `draft=True`, preserved 11 header fields + `lines`, flagged `['rounding']` (`6.97s`).
- **Corrupted PDF (`corrupted_pdf`)**: `method=Read failed`, `DOCUMENT_READ` (`0.00s`).

- **Tesseract 5.4.0 scanned PDFs & 150-photo review-needed rates**:
  - **5 scanned PDFs** (`002-clean-scan.pdf` + 4 JPEG-rendered image-only PDFs): `5/5` (`100.0%`) schema-valid; `002-clean-scan.pdf` passed with `0` validation issues, while `scan-001`..`scan-004` were safely routed to review via `GSTIN_FORMAT` (`4/5 = 80.0%` review-needed rate).
  - **150 photo-style JPEGs** (`40.6s`): `129/150` (`86.0%`) schema-valid (`2,584/3,150 = 82.0%` field accuracy), and `150/150` (`100.0%`) routed to human review (planted invoice errors or `GSTIN_FORMAT`/`MISSING_FIELD` — zero silent auto-approvals).

## Reproduce

```powershell
& .\.venv\Scripts\python.exe -m scripts.measure_accuracy --output EXTRACTION_ACCURACY.md
& .\.venv\Scripts\python.exe -m scripts.measure_accuracy --mode model --output MODEL_ACCURACY.md
```
