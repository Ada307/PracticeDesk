import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select, text

from app.config import settings
from app.db import session_scope
from app.extractor import ExtractionError, extract_document
from app.models import (
    ClientWorkspace,
    Document,
    DocumentPage,
    InvoiceExtraction,
    ProcessingJob,
    SearchChunk,
)


def _utcnow():
    return datetime.now(timezone.utc)


def build_search_chunks(
    firm_id: int,
    workspace_id: int,
    doc_id: int,
    filename: str,
    extraction_result: dict[str, Any],
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    structured = extraction_result["structured"]
    doc_type = extraction_result["document_type"]

    # 1. Entity & summary chunk for precise party/role/total lookups
    summary_parts = [f"Document: {filename} (type: {doc_type})"]
    if structured.get("invoice_number"):
        summary_parts.append(f"Document/Invoice Number: {structured['invoice_number']['value']}")
    if structured.get("original_invoice_ref"):
        summary_parts.append(f"Original Invoice Reference: {structured['original_invoice_ref']['value']}")
    if structured.get("vendor"):
        summary_parts.append(f"Supplier / Seller / Billed From: {structured['vendor']['value']}")
    if structured.get("bill_to"):
        summary_parts.append(f"Buyer / Bill To: {structured['bill_to']['value']}")
    if structured.get("manufacturer"):
        summary_parts.append(f"Manufacturer: {structured['manufacturer']['value']}")
    if structured.get("registrant"):
        summary_parts.append(f"GST Registrant: {structured['registrant']['value']}")
    for g in structured.get("gstins", []):
        summary_parts.append(f"GSTIN ({g['role']}): {g['value']}")
    if structured.get("reported_total"):
        summary_parts.append(f"Reported Total: {structured['reported_total']['value']}")
    if len(summary_parts) > 1:
        summary_text = "\n".join(summary_parts)
        chunks.append(
            {
                "firm_id": firm_id,
                "workspace_id": workspace_id,
                "document_id": doc_id,
                "page_number": 1,
                "chunk_type": "entity_summary",
                "section_title": f"{filename} - Extracted Parties & Identifiers",
                "content": summary_text,
                "parent_context": summary_text,
                "bbox_json": json.dumps([0.04, 0.04, 0.96, 0.35]),
                "anchor": "entity_summary",
            }
        )

    # 2. Page-level clause, paragraph, table_row, and handwritten chunks
    for page in extraction_result["pages"]:
        pno = page["page_number"]
        trans = page["transcription"] or ""
        lines = [ln.strip() for ln in trans.splitlines() if ln.strip()]
        if not lines:
            continue

        # Detect top-level section title on the page (e.g. "13. Schedule C: temperature-controlled shipments")
        page_section = filename
        for ln in lines[:6]:
            if re.match(r"^\d{1,2}\.\s+[A-Za-z]", ln):
                page_section = ln
                break

        # Clause-level segmentation for structured agreements / notices (numbered headings like 13.1, 13.2)
        clause_indices = [i for i, ln in enumerate(lines) if re.match(r"^\d{1,2}\.\d{1,2}\s+[A-Za-z]", ln)]
        if clause_indices:
            # Also add header lines before first clause
            if clause_indices[0] > 0:
                hdr_txt = "\n".join(lines[: clause_indices[0]])
                chunks.append(
                    {
                        "firm_id": firm_id,
                        "workspace_id": workspace_id,
                        "document_id": doc_id,
                        "page_number": pno,
                        "chunk_type": "clause",
                        "section_title": page_section,
                        "content": hdr_txt,
                        "parent_context": "\n".join(lines[: min(len(lines), clause_indices[0] + 6)]),
                        "bbox_json": json.dumps([0.04, 0.04, 0.96, 0.25]),
                        "anchor": f"p{pno}:header",
                    }
                )
            for idx_pos, start_i in enumerate(clause_indices):
                end_i = clause_indices[idx_pos + 1] if idx_pos + 1 < len(clause_indices) else len(lines)
                clause_heading = lines[start_i]
                clause_body = "\n".join(lines[start_i:end_i])
                # Skip trailing table footer repetition if huge, keep concise parent context (surrounding clauses)
                ctx_start = max(0, start_i - 4)
                ctx_end = min(len(lines), end_i + 4)
                parent_ctx = f"{page_section}\n" + "\n".join(lines[ctx_start:ctx_end])
                # Find bbox from first matching block
                bbox = None
                for blk in page.get("blocks", []):
                    if clause_heading[:24].lower() in blk["text"].lower():
                        bbox = blk["bbox"]
                        break
                chunks.append(
                    {
                        "firm_id": firm_id,
                        "workspace_id": workspace_id,
                        "document_id": doc_id,
                        "page_number": pno,
                        "chunk_type": "clause",
                        "section_title": f"{page_section} > {clause_heading}",
                        "content": clause_body,
                        "parent_context": parent_ctx,
                        "bbox_json": json.dumps(bbox or [0.04, 0.15, 0.96, 0.55]),
                        "anchor": clause_heading[:80],
                    }
                )
        else:
            # Chunk paragraphs in sliding windows of ~8 lines (keeping surrounding page context bounded)
            window = 8
            for start_i in range(0, len(lines), window):
                seg = lines[start_i : start_i + window]
                seg_text = "\n".join(seg)
                ctx_start = max(0, start_i - 3)
                ctx_end = min(len(lines), start_i + window + 3)
                parent_ctx = "\n".join(lines[ctx_start:ctx_end])
                bbox = None
                for blk in page.get("blocks", []):
                    if seg[0][:20].lower() in blk["text"].lower():
                        bbox = blk["bbox"]
                        break
                chunks.append(
                    {
                        "firm_id": firm_id,
                        "workspace_id": workspace_id,
                        "document_id": doc_id,
                        "page_number": pno,
                        "chunk_type": "paragraph",
                        "section_title": f"{filename} (Page {pno})",
                        "content": seg_text,
                        "parent_context": parent_ctx,
                        "bbox_json": json.dumps(bbox or [0.04, 0.08, 0.96, 0.9]),
                        "anchor": seg[0][:80],
                    }
                )

        # Table rows (preserving header context for each row)
        for tbl in page.get("tables", []):
            headers = tbl.get("headers", [])
            hdr_line = " | ".join(headers)
            for r_i, row in enumerate(tbl.get("rows", [])):
                row_line = " | ".join(row)
                chunks.append(
                    {
                        "firm_id": firm_id,
                        "workspace_id": workspace_id,
                        "document_id": doc_id,
                        "page_number": pno,
                        "chunk_type": "table_row",
                        "section_title": f"{filename} Table (Page {pno})",
                        "content": f"{hdr_line}\n{row_line}",
                        "parent_context": f"Columns: {hdr_line}\nRow {r_i + 1}: {row_line}",
                        "bbox_json": json.dumps(tbl.get("bbox", [0.04, 0.2, 0.96, 0.85])),
                        "anchor": row_line[:80],
                    }
                )

        # Handwritten flags
        for fr in page.get("flagged_regions", []):
            chunks.append(
                {
                    "firm_id": firm_id,
                    "workspace_id": workspace_id,
                    "document_id": doc_id,
                    "page_number": pno,
                    "chunk_type": "handwritten_note",
                    "section_title": f"{filename} Handwritten / Flagged Region (Page {pno})",
                    "content": f"Handwritten/flagged region: {fr['text']} ({fr['reason']})",
                    "parent_context": f"Page {pno} flagged region: {fr['text']} | Confidence: {fr['confidence']}",
                    "bbox_json": json.dumps(fr["bbox"]),
                    "anchor": fr["anchor"],
                }
            )

    return chunks


class BackgroundWorkerPool:
    def __init__(self):
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._claim_lock = threading.Lock()
        self._last_firm_id: int | None = None

    def start(self) -> None:
        if self._threads:
            return
        self._stop_event.clear()
        self.recover_interrupted_jobs()
        for i in range(settings.WORKER_THREADS):
            t = threading.Thread(target=self._run_loop, name=f"pd-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()

    def recover_interrupted_jobs(self) -> int:
        recovered = 0
        with session_scope() as db:
            stuck = db.scalars(select(ProcessingJob).where(ProcessingJob.status == "Processing")).all()
            for job in stuck:
                doc = db.get(Document, job.document_id)
                if job.attempts < job.max_attempts:
                    job.status = "Queued"
                    job.stage = "queued"
                    job.error_message = "Recovered after server restart; re-queued automatically."
                    if doc:
                        doc.status = "Queued"
                else:
                    job.status = "Failed"
                    job.stage = "failed_extraction"
                    job.error_message = "Interrupted and exceeded maximum retry attempts."
                    job.finished_at = _utcnow()
                    if doc:
                        doc.status = "Failed"
                recovered += 1
        return recovered

    def _claim_next_job(self) -> int | None:
        with self._claim_lock:
            with session_scope() as db:
                queued = db.scalars(
                    select(ProcessingJob)
                    .where(ProcessingJob.status == "Queued")
                    .order_by(ProcessingJob.created_at.asc(), ProcessingJob.id.asc())
                ).all()
                if not queued:
                    return None

                # Fair round-robin across firms so one busy firm cannot starve others
                chosen = None
                if self._last_firm_id is not None:
                    for j in queued:
                        if j.firm_id != self._last_firm_id:
                            chosen = j
                            break
                if chosen is None:
                    chosen = queued[0]

                self._last_firm_id = chosen.firm_id
                chosen.status = "Processing"
                chosen.stage = "extracting"
                chosen.attempts += 1
                chosen.started_at = _utcnow()
                chosen.error_message = None
                doc = db.get(Document, chosen.document_id)
                if doc:
                    doc.status = "Processing"
                return chosen.id

    def _process_job(self, job_id: int) -> None:
        with session_scope() as db:
            job = db.get(ProcessingJob, job_id)
            if not job:
                return
            doc = db.get(Document, job.document_id)
            if not doc:
                job.status = "Failed"
                job.stage = "failed_extraction"
                job.error_message = "Document record missing."
                job.finished_at = _utcnow()
                return
            file_abs = settings.UPLOADS_DIR / doc.storage_relpath
            doc_id = doc.id
            firm_id = doc.firm_id
            ws_id = doc.workspace_id
            filename = doc.filename
            file_ext = doc.file_ext
            sim_err = job.simulate_transient_error and settings.ENABLE_DEMO_FAULT_INJECTION

        try:
            if sim_err:
                raise ExtractionError(
                    "Simulated transient OCR/storage error on first attempt (safe to retry).",
                    stage="failed_extraction",
                )

            extraction = extract_document(file_abs, file_ext, doc_id, settings.RENDERS_DIR)

            with session_scope() as db:
                j = db.get(ProcessingJob, job_id)
                if j:
                    j.stage = "indexing"

            chunks = build_search_chunks(firm_id, ws_id, doc_id, filename, extraction)

            # Atomic publication: clean up any previous outputs for idempotency, insert all, bump index_revision
            with session_scope() as db:
                db.execute(text("DELETE FROM search_fts WHERE document_id = :doc_id"), {"doc_id": doc_id})
                db.query(SearchChunk).filter(SearchChunk.document_id == doc_id).delete()
                db.query(DocumentPage).filter(DocumentPage.document_id == doc_id).delete()
                db.query(InvoiceExtraction).filter(InvoiceExtraction.document_id == doc_id).delete()

                for p in extraction["pages"]:
                    db.add(
                        DocumentPage(
                            document_id=doc_id,
                            workspace_id=ws_id,
                            page_number=p["page_number"],
                            extraction_method=p["extraction_method"],
                            width=p["width"],
                            height=p["height"],
                            rotation_applied=p["rotation_applied"],
                            transcription=p["transcription"],
                            blocks_json=json.dumps(p["blocks"]),
                            tables_json=json.dumps(p["tables"]),
                            flagged_regions_json=json.dumps(p["flagged_regions"]),
                            render_relpath=p["render_relpath"],
                        )
                    )

                db.add(
                    InvoiceExtraction(
                        document_id=doc_id,
                        workspace_id=ws_id,
                        document_type=extraction["document_type"],
                        structured_json=json.dumps(extraction["structured"]),
                        warnings_json=json.dumps(extraction["warnings"]),
                    )
                )

                chunk_objs: list[SearchChunk] = []
                for ch in chunks:
                    obj = SearchChunk(**ch)
                    db.add(obj)
                    chunk_objs.append(obj)
                db.flush()

                for obj in chunk_objs:
                    db.execute(
                        text(
                            "INSERT INTO search_fts (chunk_id, workspace_id, document_id, section_title, content) "
                            "VALUES (:cid, :wid, :did, :sec, :cnt)"
                        ),
                        {
                            "cid": obj.id,
                            "wid": ws_id,
                            "did": doc_id,
                            "sec": obj.section_title,
                            "cnt": obj.content,
                        },
                    )

                doc = db.get(Document, doc_id)
                ws = db.get(ClientWorkspace, ws_id)
                job = db.get(ProcessingJob, job_id)
                if doc:
                    doc.page_count = extraction["page_count"]
                    doc.document_type = extraction["document_type"]
                    doc.warnings_json = json.dumps(extraction["warnings"])
                    doc.status = "Ready"
                if ws:
                    ws.index_revision += 1
                if job:
                    job.status = "Ready"
                    job.stage = "completed"
                    job.error_message = None
                    job.finished_at = _utcnow()

        except Exception as exc:
            stage = exc.stage if isinstance(exc, ExtractionError) else "failed_indexing"
            with session_scope() as db:
                job = db.get(ProcessingJob, job_id)
                doc = db.get(Document, doc_id)
                if job:
                    job.status = "Failed"
                    job.stage = stage
                    job.error_message = str(exc)
                    job.simulate_transient_error = False  # Only fail once for safe demo retry
                    job.finished_at = _utcnow()
                if doc:
                    doc.status = "Failed"

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            job_id = self._claim_next_job()
            if job_id is None:
                time.sleep(settings.WORKER_POLL_INTERVAL_SEC)
                continue
            self._process_job(job_id)


worker_pool = BackgroundWorkerPool()
