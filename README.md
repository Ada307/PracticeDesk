# PracticeDesk — Document Intelligence for Accountants

Multi-tenant document extraction, background processing, and evidence-backed Q&A SaaS built for the Unified Business Interface Private Limited SDE take-home assignment.

## Implemented Features

- **Multi-Tenant Auth & Authorization**: Registration, login, independent practice creation, `owner`/`admin`/`accountant`/`client_user` roles, client workspace management, `scrypt` password hashing, HMAC-SHA256 signed session tokens, and strict server-side firm + workspace isolation on every endpoint.
- **Document Extraction Pipeline**: Supports PDF, PNG, and JPEG (up to 25 MB, 60 pages/PDF, 50 PDFs/workspace). Uses PyMuPDF + `pdfplumber` for selectable-text PDFs and dense multi-page tables, and Pillow + Tesseract (`osd` + `psm 6`) for scanned/rotated documents. Isolates blue-ink handwritten annotations and flags ambiguous/illegible marks (`needs_manual_review=True`) with normalized bounding boxes instead of inventing text.
- **Invoice & Register Parsing + Reconciliation**: Extracts vendor/seller, bill-to party, manufacturer, GST registrant, GSTINs (by role), line items (preserving missing vs. zero), totals, and reports arithmetic discrepancies without silently altering printed numbers.
- **Reliable Background Queue**: Persistent SQLite-backed `ProcessingJob` queue with bounded worker threads, fair round-robin scheduling across firms, SHA-256 content deduplication per workspace, startup crash recovery for interrupted jobs, isolated failure handling (`failed_extraction` vs `failed_indexing`), atomic index publication, and idempotent retries.
- **Evidence-Backed Search & Query Cache**: SQLite FTS5/BM25 retrieval with multi-signal phrase/section/clause reranking, parent-context expansion, strict entity-role separation, honest `"Not found in the indexed documents."` fallback, clickable page + bounding-box citations, and a bounded LRU/TTL query cache (`HIT`/`MISS`) invalidated automatically via workspace `index_revision`.
- **Clean Accounting UI**: Responsive light navy/white/gray interface served directly by FastAPI.

## Technology Stack

- **Backend**: Python 3.13, FastAPI, Uvicorn, SQLAlchemy, SQLite (WAL + FTS5)
- **Extraction & OCR**: PyMuPDF (`pymupdf`), `pdfplumber`, Pillow, Tesseract OCR (`pytesseract`)
- **Frontend**: Vanilla HTML, CSS, JavaScript
- **Testing & Deployment**: Pytest, HTTPX, Docker, Render blueprint (`render.yaml`)

## Local Setup & Run Instructions

System dependency: Tesseract OCR (`tesseract-ocr` / `brew install tesseract`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# Start server (auto-seeds demo firms/workspaces on first run when AUTO_SEED_DEMO=true)
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000`.

## Demo Accounts & Workspaces

When `AUTO_SEED_DEMO=true` on a fresh database, `app/seed.py` seeds two independent accounting firms (`Apex Ledger LLP` and `Harbor Tax Partners`), client workspaces (`Juniper Transit`, `Meridian Venue Works`, `Cedar Fulfilment`, and `Pine Studio`), an assigned accountant, an unassigned accountant (`unassigned@apexledger.demo`), a client user (`client.juniper@demo.local`), and ingests the supplied fixture documents. See `app/seed.py` or your private submission notes for the demo login credentials (not hardcoded in UI or documentation).

## Documentation & Evaluation

- High-Level Design: [HLD/ARCHITECTURE.md](HLD/ARCHITECTURE.md)
- Low-Level Design: [LLD/DESIGN.md](LLD/DESIGN.md)
- Evaluation Report: [EVALUATION.md](EVALUATION.md)

## Running Tests & Evaluation

```bash
python3 -m pytest -v
python3 -m scripts.run_evaluation
```

## Deployment & Persistence Notes

Configured for Docker hosting via `Dockerfile` and `render.yaml` (`PORT` and `DATA_DIR` environment variables, `/health` probe). On free-tier hosts with ephemeral filesystems (such as Render free tier), `DATA_DIR` resets on container restart/redeploy; `AUTO_SEED_DEMO=true` automatically re-initializes the demo firms and fixtures on boot, while durable production deployments should attach a persistent disk or migrate to PostgreSQL + object storage as detailed in `HLD/ARCHITECTURE.md`.

## Disclosure of AI Tools & External APIs

- **External APIs**: None required. The application runs 100% locally on CPU without paid LLM or cloud OCR keys.
- **AI Coding Tools**: Built with the assistance of an AI coding agent (Antigravity / Gemini) used for code generation, refactoring, and test verification; all extraction, retrieval, and test outputs were executed and verified locally.
