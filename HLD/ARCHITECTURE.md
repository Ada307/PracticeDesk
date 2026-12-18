# PracticeDesk — High-Level Design (HLD)

## 1. System Architecture Overview

PracticeDesk is a multi-tenant Document Intelligence SaaS for accounting practices. It separates request-serving APIs, persistent job queuing, bounded OCR/PDF extraction workers, atomic search-index publication, ranked retrieval with query caching, and tenant-scoped UI workflows.

```mermaid
flowchart LR
    U["Accountant / Client Browser"] -->|HTTPS + Signed Session| API["FastAPI REST + Static UI"]
    API -->|RBAC + Firm/Workspace Check| AUTH["Auth & Tenant Guard"]
    API -->|Store File Bytes| STORE["File Storage (DATA_DIR / Object Store)"]
    API -->|Enqueue Job (202 Accepted)| DB[("SQLite / PostgreSQL + FTS5")]
    API -->|Search + LRU/TTL Cache| RET["Retrieval & Reranker"]
    RET --> DB

    subgraph BG["Bounded Background Workers (Fair Per-Firm Scheduling)"]
        W1["Worker Thread 1"]
        W2["Worker Thread 2"]
    end

    BG -->|Claim Queued Job (Round-Robin by Firm)| DB
    BG -->|Read Bytes| STORE
    BG -->|PyMuPDF + pdfplumber + Pillow + Tesseract| EXT["Extraction Pipeline"]
    EXT -->|Atomic Tx: Pages + Structured + Chunks + Bump index_revision| DB
    EXT -->|Rendered Page PNGs| STORE
```

## 2. Upload, Processing, Indexing, and Chat Flows

1. **Upload Flow**: Client uploads a batch of PDF/PNG/JPEG files to `/api/workspaces/{ws_id}/documents`. The API validates firm and workspace membership, validates file extension, size limit (`25 MB`), and magic bytes, computes `SHA-256`, enforces per-workspace deduplication (`UNIQUE(workspace_id, sha256_hash)`), writes the file to an isolated path (`firm_{id}/ws_{id}/doc_{id}{ext}`), inserts `Document(status="Queued")` and `ProcessingJob(status="Queued")`, and returns `HTTP 202` immediately.
2. **Background Processing & Atomic Indexing**: Bounded workers claim jobs in round-robin order across firms (`_last_firm_id` fairness). Text-layer PDF pages use PyMuPDF + `pdfplumber`; scanned/image pages use Pillow preprocessing + Tesseract OSD orientation correction + Tesseract OCR + blue-ink handwritten region isolation. Once extraction and chunking finish, a single database transaction deletes any prior partial outputs, writes `DocumentPage`, `InvoiceExtraction`, `SearchChunk`, and `search_fts` rows, increments `ClientWorkspace.index_revision`, and sets `status="Ready"`. Existing `Ready` documents remain searchable throughout.
3. **Chat & Retrieval Flow**: Queries hit an in-memory bounded LRU/TTL cache keyed by `(firm_id, workspace_id, user_id, normalized_query, doc_filter, index_revision, config_version)`. Cache misses execute SQLite FTS5/BM25 scoped to `workspace_id`, `firm_id`, and `status='Ready'`, rerank with phrase/section/clause specificity signals, enforce strict entity-role separation (`Supplier`, `Bill-to`, `Manufacturer`, `GST Registrant`), and return either grounded citations or `"Not found in the indexed documents."`

## 3. Firm and Client Isolation Boundaries

- **Firm Tenant Boundary**: Users belong to firms via `FirmMembership(firm_id, user_id, role)`. Cross-firm requests are rejected with `HTTP 403`.
- **Client Workspace Boundary**: `owner`/`admin` users manage workspaces within their firm. `accountant` and `client_user` accounts require explicit `WorkspaceMembership(workspace_id, user_id)`. Unassigned accountants inside the same firm are rejected with `HTTP 403`.
- **Resource & Cache Isolation**: Every document, job, page render, JSON export, original file download, chat message (`user_id + workspace_id`), and cache key includes `firm_id` and `workspace_id`.

## 4. Production-Scale Assumptions (Thousands of Accountants)

- **Active Users**: 5,000 accountants across ~1,200 independent practices; ~800 concurrent peak users during tax filing week.
- **Document Inflow**: ~60,000 documents/day (~40% selectable PDFs, ~60% scanned/mixed PDFs & images, average 4 pages/doc -> ~240,000 pages/day; ~144,000 OCR pages/day). Peak burst: ~5x average (~10 OCR pages/sec).
- **Query Traffic**: ~250,000 chat/search queries/day (~15 QPS peak, 85% read-heavy).

## 5. Capacity Plan, Scaling, and Signals

- **Independent Scaling**:
  - *API Tier*: Stateless FastAPI containers behind an ALB/load balancer (4-8 replicas, ~2 vCPU each) handle auth, uploads, and search.
  - *OCR Workers*: Separate CPU-autoscaled worker pool. At ~0.4s/page on 1 vCPU, 10 OCR pages/sec peak requires ~6-10 dedicated worker vCPUs (autoscaled on queue depth).
  - *Indexing / Retrieval*: Read replicas for search queries; primary DB for writes and job state transitions.
- **Observability Signals**:
  - *Backlog & Queue Age*: `COUNT(status='Queued')`, `MAX(now - created_at)` per firm and globally; alert if p95 queue wait > 60s.
  - *Error Rates*: Job failures split by `failed_extraction` vs `failed_indexing`, OCR timeout rate, HTTP 5xx rate.
  - *Query Latency*: p50/p95/p99 search latency and cache hit ratio (`HIT / (HIT + MISS)`).
- **Per-Firm Quotas & Fair Scheduling**:
  - Prototype uses round-robin firm selection across `ProcessingJob` rows.
  - Production uses per-firm token-bucket / weighted fair queues (e.g., max 4 concurrent OCR jobs per firm, per-firm daily page quotas) so one firm uploading 500 scans cannot starve smaller practices.
- **OCR / Model Dependency Failure Handling**:
  - Strict per-page `OCR_TIMEOUT_SEC` (25s), bounded retries (`max_attempts=3`) with exponential backoff, circuit breaker if external vision/LLM provider is configured and slow/unavailable (falling back to deterministic Tesseract + extractive answers so core workflow stays operational).

## 6. Prototype vs. Production Trade-Offs

| Concern | Prototype (Current) | Production Target | Storage & Cost Trade-off |
|---|---|---|---|
| Database & Search | SQLite (WAL) + FTS5 | PostgreSQL + `tsvector`/BM25 or OpenSearch | Zero infra cost now; Postgres avoids single-writer lock under heavy concurrent writes |
| Job Queue | `processing_jobs` table + thread pool | Redis Streams / SQS + Celery/Dramatiq workers | Simple crash recovery in SQLite; dedicated broker enables multi-host autoscaling |
| File & Render Storage | Local `DATA_DIR` volume | S3 / GCS with signed/proxied access | Local disk is free/ephemeral on free PaaS; object storage gives 11-nines durability |
| Query Cache | Per-process `OrderedDict` LRU+TTL | Redis cluster keyed with `index_revision` | Zero latency in single process; shared Redis keeps cache coherent across API pods |
