# Final Submission Checklist

- [x] Application source code (`app/`), templates (`templates/`), schemas (`schemas/`), scripts (`scripts/`), and tests (`tests/`) complete
- [x] 150 synthetic PDFs, 150 JPEGs, `002-clean-scan.pdf`, `samples/manifest.json`, and `samples/gstr2b-sample.json` present
- [x] Automated test suite passing (`57 passed, 2 skipped` on Windows host; Windows OCR integration test passes when `OCR_ENGINE=windows`)
- [x] Live Chrome UI verification completed across `/`, `/dashboard`, `/invoices/{id}/review`, `/reconcile`, `/admin`, and styled `404` error page
- [x] `EXTRACTION_ACCURACY.md` updated with real benchmark measurements
- [x] `README.md`, `CHANGELOG.md`, `TEST_REPORT.md`, `ARCHITECTURE.md`, `DEMO_SCRIPT.md`, and `RELEASE_NOTES.md` updated
- [x] Docker files (`Dockerfile`, `docker-compose.yml`, `.dockerignore`, `scripts/docker_entrypoint.py`) added
- [x] Clean release ZIP packaged in `release/gst-invoice-inbox-v1.0.0.zip` excluding `.env`, API keys, `.venv/`, and `storage/*.sqlite3`
- [ ] Start Docker Desktop and run `docker compose up --build` if demonstrating via Docker
- [ ] Record 5-minute demo video using `DEMO_SCRIPT.md`
