# PracticeDesk — Low-Level Design (LLD)

## 1. Entity-Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ FIRM_MEMBERSHIPS : has
    FIRMS ||--o{ FIRM_MEMBERSHIPS : contains
    FIRMS ||--o{ CLIENT_WORKSPACES : owns
    CLIENT_WORKSPACES ||--o{ WORKSPACE_MEMBERSHIPS : grants
    USERS ||--o{ WORKSPACE_MEMBERSHIPS : assigned
    CLIENT_WORKSPACES ||--o{ DOCUMENTS : stores
    DOCUMENTS ||--|| PROCESSING_JOBS : tracked_by
    DOCUMENTS ||--o{ DOCUMENT_PAGES : has
    DOCUMENTS ||--o| INVOICE_EXTRACTIONS : produces
    DOCUMENTS ||--o{ SEARCH_CHUNKS : indexed_as
    CLIENT_WORKSPACES ||--o{ CHAT_MESSAGES : scopes
    USERS ||--o{ CHAT_MESSAGES : authors
```

## 2. Core Data Models (`app/models.py`)

- `User(id, email, full_name, password_hash, created_at)` — `scrypt` salted password hash.
- `Firm(id, name, created_by_user_id, created_at)` — Top-level tenant.
- `FirmMembership(id, firm_id, user_id, role)` — `owner | admin | accountant | client_user`, `UNIQUE(firm_id, user_id)`.
- `ClientWorkspace(id, firm_id, name, index_revision)` — Client container; `index_revision` increments atomically on index publication.
- `WorkspaceMembership(id, workspace_id, user_id, role)` — Explicit client access grant, `UNIQUE(workspace_id, user_id)`.
- `Document(id, firm_id, workspace_id, uploaded_by_user_id, filename, content_type, file_ext, file_size_bytes, sha256_hash, storage_relpath, page_count, document_type, status, warnings_json)` — `UNIQUE(workspace_id, sha256_hash)`.
- `ProcessingJob(id, firm_id, workspace_id, document_id, status, stage, attempts, max_attempts, simulate_transient_error, error_message, started_at, finished_at)`.
- `DocumentPage(id, document_id, workspace_id, page_number, extraction_method, width, height, rotation_applied, transcription, blocks_json, tables_json, flagged_regions_json, render_relpath)`.
- `InvoiceExtraction(id, document_id, workspace_id, document_type, structured_json, warnings_json)`.
- `SearchChunk(id, firm_id, workspace_id, document_id, page_number, chunk_type, section_title, content, parent_context, bbox_json, anchor)` + virtual `search_fts` FTS5 table.
- `ChatMessage(id, firm_id, workspace_id, user_id, role, content, citations_json, cache_status, document_filter_id, created_at)`.

## 3. Upload-to-Search Sequence Diagram

```mermaid
sequenceDiagram
    actor User
    participant API as FastAPI API
    participant DB as SQLite + FTS5
    participant Worker as Background Worker
    participant Ext as PyMuPDF/Tesseract

    User->>API: POST /api/workspaces/{ws_id}/documents (files)
    API->>DB: Verify FirmMembership & WorkspaceMembership
    API->>DB: Validate bytes + SHA-256 dedup check
    API->>DB: Insert Document(Queued) + ProcessingJob(Queued)
    API-->>User: 202 Accepted (document_id, job_id)

    Worker->>DB: Fair round-robin claim -> Processing (stage=extracting)
    Worker->>Ext: Extract text/tables (PyMuPDF/pdfplumber) or OCR (Tesseract)
    Ext-->>Worker: Pages, bounding boxes, structured invoice, warnings
    Worker->>DB: Stage=indexing -> Begin atomic transaction
    Worker->>DB: DELETE prior outputs for document_id (idempotent)
    Worker->>DB: INSERT DocumentPage, InvoiceExtraction, SearchChunk, search_fts
    Worker->>DB: UPDATE index_revision += 1, Document=Ready, Job=Ready

    User->>API: POST /api/workspaces/{ws_id}/chat (question)
    API->>API: Check Bounded LRU/TTL Cache (MISS)
    API->>DB: FTS5 MATCH WHERE workspace_id & status='Ready'
    API->>API: Rerank + Role Separation + Grounded Synthesis
    API-->>User: Answer + Citations (doc_id, page, bbox) + cache_status=MISS
```

## 4. Job State Transitions, Retries, and Recovery

- **States**: `Queued` -> `Processing` -> `Ready` | `Failed`.
- **Stages**: `queued` -> `extracting` -> `indexing` -> `completed` | `failed_extraction` | `failed_indexing`.
- **Deduplication**: `UNIQUE(workspace_id, sha256_hash)` prevents duplicate documents and duplicate search hits when identical bytes are uploaded again (even under a different filename). Same filename with different bytes yields a different SHA-256 and creates a new document.
- **Idempotent Retries**: Only `Failed` jobs with `attempts < max_attempts` (`3`) can be retried via `POST /api/workspaces/{ws_id}/jobs/{job_id}/retry`. On publication, all prior `DocumentPage`, `InvoiceExtraction`, `SearchChunk`, and `search_fts` rows for `document_id` are deleted inside the same commit transaction before inserting new rows.
- **Startup Recovery**: `BackgroundWorkerPool.recover_interrupted_jobs()` runs on application startup and resets any `Processing` jobs left mid-flight during a crash/restart back to `Queued` (or `Failed` if `attempts >= max_attempts`).

## 5. Authorization & Citation Mapping

- **Auth**: Passwords hashed with `hashlib.scrypt` (random 16-byte salt). Sessions signed with HMAC-SHA256 (`Authorization: Bearer` or `HttpOnly` cookie `pd_session`).
- **RBAC**: `require_workspace_access` verifies `FirmMembership` first (cross-firm -> `403`), then grants `owner`/`admin` within the firm or checks `WorkspaceMembership` for `accountant`/`client_user` (unassigned same-firm -> `403`).
- **Citations**: Every extracted field, line item, flagged region, and search chunk stores `{document_id, page_number (1-based), bbox ([x0,y0,x1,y1] normalized), anchor}`. Clicking a citation in chat loads `/api/workspaces/{ws_id}/documents/{doc_id}/extraction` and `/pages/{page}/image` and draws the bounding box overlay.

## 6. Cache Key & Invalidation

- **Key**: `(firm_id, workspace_id, user_id, normalized_query, document_filter_id or "ALL", workspace.index_revision, RETRIEVAL_CONFIG_VERSION)`
- **Bounds**: `CACHE_MAX_SIZE=256` (LRU eviction), `CACHE_TTL_SECONDS=300`.
- **Invalidation**: `ClientWorkspace.index_revision` increments atomically whenever a document finishes indexing, so subsequent queries compute a fresh key and never serve stale or pre-index answers.

## 7. API Contracts (Summary)

- `GET /health` -> `200 {"status": "ok", "queue": {"queued": 0, "processing": 0}}`
- `POST /api/auth/register` `{email, full_name, password, practice_name?}` -> `201 {access_token, user, firms, workspaces}`
- `POST /api/auth/login` `{email, password}` -> `200 {access_token, user, firms, workspaces}`
- `GET /api/auth/me` -> `200 {user, firms, workspaces}`
- `POST /api/firms` `{name}` -> `201 {id, name, role}`
- `POST /api/firms/{firm_id}/workspaces` `{name}` -> `201 {id, firm_id, name, index_revision}`
- `POST /api/firms/{firm_id}/members` `{email, full_name?, password?, role}` -> `201`
- `POST /api/workspaces/{ws_id}/members` `{email, role?}` -> `201`
- `POST /api/workspaces/{ws_id}/documents` (multipart `files`, `simulate_transient_error`) -> `202 {accepted, rejected}`
- `GET /api/workspaces/{ws_id}/documents` -> `200 {workspace, documents}`
- `GET /api/workspaces/{ws_id}/jobs/{job_id}` -> `200 {id, status, stage, attempts, max_attempts, error_message}`
- `POST /api/workspaces/{ws_id}/jobs/{job_id}/retry` -> `200`
- `GET /api/workspaces/{ws_id}/documents/{doc_id}/extraction` -> `200 {document, structured, pages}`
- `GET /api/workspaces/{ws_id}/documents/{doc_id}/export` -> `200` JSON attachment
- `GET /api/workspaces/{ws_id}/documents/{doc_id}/file` -> original file download
- `GET /api/workspaces/{ws_id}/documents/{doc_id}/pages/{page}/image` -> PNG page render
- `POST /api/workspaces/{ws_id}/chat` `{question, document_id?}` -> `200 {answer, found, citations, roles_summary, cache_status, index_revision}`
- `GET /api/workspaces/{ws_id}/chat` & `DELETE /api/workspaces/{ws_id}/chat`
