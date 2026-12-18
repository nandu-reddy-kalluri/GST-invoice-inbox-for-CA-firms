# Release Notes — v1.0.0

**Product**: GST Invoice Inbox for CA Firms  
**Version**: 1.0.0

## Highlights
- **End-to-end GST invoice workflow**: Single & batch PDF/image uploads, PDF text + OCR + optional LLM/Gemini Vision extraction, 18+ GST validation rules (`Decimal` paise-exact), side-by-side review with revision locking, and field-level audit history.
- **Exports**: Approved invoice CSV (formula-injection safe), monthly purchase register + CSV, and Tally purchase voucher XML (`schemas/tally_purchase_export.xsd`).
- **GSTR-2B reconciliation**: Portal JSON import scoped by client GSTIN and statement period, identifying `Matched`, `Amount/Tax Mismatch`, `Missing in Books`, `Missing in 2B`, and `Manual Review` items with CSV export.
- **Role-based Admin UI**: Server-enforced `admin` role for managing clients, GSTINs, per-client Tally ledger mappings, financial years, and staff permissions.
- **Docker support**: `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `/health` check, and non-interactive container bootstrap.

## Known Limitations
- Domestic positive INR purchase invoices only (credit/debit notes, RCM, cess, SEZ/exports, and HSN/SAC validation are deferred).
- Live TallyPrime XML import and Docker container build (host Docker Desktop daemon stopped) remain unverified.
