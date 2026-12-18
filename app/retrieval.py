import json
import re
import threading
import time
from collections import OrderedDict
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ClientWorkspace, Document, InvoiceExtraction, SearchChunk

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "belongs", "by", "can", "cite",
    "did", "do", "does", "for", "from", "how", "i", "if", "in", "into", "is",
    "it", "its", "listed", "me", "of", "on", "or", "our", "per", "please",
    "say", "separately", "show", "state", "supplied", "supply", "that", "the",
    "their", "them", "there", "this", "to", "us", "was", "we", "were", "what",
    "when", "where", "which", "who", "whose", "why", "with", "you", "your",
}


class BoundedQueryCache:
    def __init__(self, max_size: int = 256, ttl_seconds: int = 300):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._store: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            ts, value = entry
            if now - ts > self.ttl_seconds:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: tuple, value: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (now, value)
            while len(self._store) > self.max_size:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


query_cache = BoundedQueryCache(
    max_size=settings.CACHE_MAX_SIZE,
    ttl_seconds=settings.CACHE_TTL_SECONDS,
)


def _normalize_query(q: str) -> str:
    return re.sub(r"\s+", " ", q.strip().lower())


def _extract_terms(norm_query: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", norm_query)
    expanded: list[str] = []
    for tok in tokens:
        if tok in STOPWORDS or len(tok) < 2:
            continue
        expanded.append(tok)
        if "-" in tok:
            for sub in tok.split("-"):
                if sub and sub not in STOPWORDS and len(sub) >= 2:
                    expanded.append(sub)
    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for t in expanded:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _build_fts_query(terms: list[str]) -> str:
    safe = [re.sub(r"[^a-z0-9]", "", t) for t in terms]
    safe = [t for t in safe if len(t) >= 2]
    if not safe:
        return ""
    return " OR ".join(f'"{t}"' for t in safe[:16])


def _extract_role_summary(extractions: list[tuple[Document, InvoiceExtraction]], cited_doc_ids: set[int]) -> list[str]:
    lines: list[str] = []
    for doc, ext in extractions:
        if doc.id not in cited_doc_ids:
            continue
        try:
            data = json.loads(ext.structured_json)
        except Exception:
            continue
        parts: list[str] = []
        if data.get("vendor"):
            parts.append(f"Supplier/Seller: {data['vendor']['value']}")
        if data.get("bill_to"):
            parts.append(f"Bill-to: {data['bill_to']['value']}")
        if data.get("manufacturer"):
            parts.append(f"Manufacturer: {data['manufacturer']['value']}")
        if data.get("registrant"):
            parts.append(f"GST Registrant: {data['registrant']['value']}")
        for g in data.get("gstins", []):
            parts.append(f"GSTIN ({g['role']}): {g['value']}")
        if data.get("invoice_number"):
            parts.append(f"Doc#: {data['invoice_number']['value']}")
        if data.get("original_invoice_ref"):
            parts.append(f"Original Invoice Ref: {data['original_invoice_ref']['value']}")
        if data.get("reported_total"):
            cur = data["currency"]["value"] if data.get("currency") else ""
            parts.append(f"Printed Total: {cur} {data['reported_total']['value']:,.2f}".strip())
        if parts:
            lines.append(f"- {doc.filename} ({data.get('document_type', 'document')}): " + " | ".join(parts))
    return lines


def _extract_focused_sentences(text_block: str, terms: list[str], max_sentences: int = 3) -> str:
    joined = re.sub(r"\s*\n\s*", " ", text_block.strip())
    sents = re.split(r"(?<=[.!?])\s+", joined)
    scored: list[tuple[float, int, str]] = []
    for idx, s in enumerate(sents):
        s_clean = s.strip()
        if not s_clean:
            continue
        low = s_clean.lower()
        hits = sum(1 for t in terms if t in low)
        if hits > 0:
            bonus = 0.5 if any(k in low for k in ("calendar days", "business days", "overrides", "deadline", "gstin", "manufacturer", "supplier", "does not change")) else 0.0
            scored.append((hits + bonus, -idx, s_clean))
    if not scored:
        return " ".join(sents[:max_sentences])
    scored.sort(reverse=True)
    chosen = [item[2] for item in scored[:max_sentences]]
    return " ".join(chosen)


def search_and_answer(
    db: Session,
    firm_id: int,
    workspace: ClientWorkspace,
    user_id: int,
    question: str,
    document_id: int | None = None,
) -> dict[str, Any]:
    norm_q = _normalize_query(question)
    cache_key = (
        firm_id,
        workspace.id,
        user_id,
        norm_q,
        document_id if document_id is not None else "ALL",
        workspace.index_revision,
        settings.RETRIEVAL_CONFIG_VERSION,
    )
    cached = query_cache.get(cache_key)
    if cached is not None:
        return {
            **cached,
            "cache_status": "HIT",
            "cache_key": {
                "firm_id": firm_id,
                "workspace_id": workspace.id,
                "user_id": user_id,
                "document_filter": document_id,
                "index_revision": workspace.index_revision,
                "config_version": settings.RETRIEVAL_CONFIG_VERSION,
            },
        }

    # Check if workspace has any Ready documents
    ready_docs_stmt = select(Document).where(
        Document.workspace_id == workspace.id,
        Document.firm_id == firm_id,
        Document.status == "Ready",
    )
    if document_id is not None:
        ready_docs_stmt = ready_docs_stmt.where(Document.id == document_id)
    ready_docs = db.scalars(ready_docs_stmt).all()
    ready_doc_map = {d.id: d for d in ready_docs}

    if not ready_docs:
        result = {
            "answer": "Not found in the indexed documents.",
            "found": False,
            "citations": [],
            "roles_summary": [],
            "index_revision": workspace.index_revision,
        }
        query_cache.set(cache_key, result)
        return {
            **result,
            "cache_status": "MISS",
            "cache_key": {
                "firm_id": firm_id,
                "workspace_id": workspace.id,
                "user_id": user_id,
                "document_filter": document_id,
                "index_revision": workspace.index_revision,
                "config_version": settings.RETRIEVAL_CONFIG_VERSION,
            },
        }

    terms = _extract_terms(norm_q)
    fts_q = _build_fts_query(terms)
    if not fts_q:
        result = {
            "answer": "Not found in the indexed documents.",
            "found": False,
            "citations": [],
            "roles_summary": [],
            "index_revision": workspace.index_revision,
        }
        query_cache.set(cache_key, result)
        return {
            **result,
            "cache_status": "MISS",
            "cache_key": {
                "firm_id": firm_id,
                "workspace_id": workspace.id,
                "user_id": user_id,
                "document_filter": document_id,
                "index_revision": workspace.index_revision,
                "config_version": settings.RETRIEVAL_CONFIG_VERSION,
            },
        }

    sql = """
        SELECT c.id, c.document_id, c.page_number, c.chunk_type, c.section_title,
               c.content, c.parent_context, c.bbox_json, c.anchor,
               bm25(search_fts, 3.0, 1.0) AS bm25_score
        FROM search_fts
        JOIN search_chunks c ON c.id = search_fts.chunk_id
        JOIN documents d ON d.id = c.document_id
        WHERE search_fts MATCH :q
          AND c.workspace_id = :ws_id
          AND c.firm_id = :firm_id
          AND d.status = 'Ready'
    """
    params: dict[str, Any] = {"q": fts_q, "ws_id": workspace.id, "firm_id": firm_id}
    if document_id is not None:
        sql += " AND c.document_id = :doc_id"
        params["doc_id"] = document_id
    sql += " ORDER BY bm25_score ASC LIMIT 80"

    rows = db.execute(text(sql), params).mappings().all()

    # Build bigrams and key multi-word phrases for reranking
    raw_words = [w for w in re.findall(r"[a-z0-9\-]+", norm_q) if w not in STOPWORDS]
    bigrams = [f"{raw_words[i]} {raw_words[i+1]}" for i in range(len(raw_words) - 1)]

    ranked: list[dict[str, Any]] = []
    for r in rows:
        sec_low = (r["section_title"] or "").lower()
        cnt_low = (r["content"] or "").lower()
        combined = f"{sec_low}\n{cnt_low}"

        matched_terms = [t for t in terms if re.search(rf"\b{re.escape(t)}\b", combined) or t in combined]
        term_cov = len(matched_terms) / max(1, len(terms))
        if not matched_terms:
            continue

        bm25_pos = max(0.0, -float(r["bm25_score"]))
        phrase_hits = sum(1 for bg in bigrams if bg in combined)
        sec_hits = sum(1 for t in terms if t in sec_low)

        score = bm25_pos * 0.4 + term_cov * 5.0 + phrase_hits * 2.2 + sec_hits * 1.4
        if r["chunk_type"] == "clause":
            score += 0.6
            if "operative requirement" in cnt_low or "overrides" in cnt_low:
                score += 1.2
        elif r["chunk_type"] == "entity_summary":
            if any(k in norm_q for k in ("who", "supplier", "manufacturer", "gstin", "bill", "total")):
                score += 1.5
        if any(k in norm_q for k in ("deadline", "claim", "remedy", "days")) and re.search(r"\b\d+\s+(?:calendar|business)\s+days\b", cnt_low):
            score += 2.5
        if "notice" in norm_q and ("does not change or state" in cnt_low or "service notice" in sec_low or "incident notice" in cnt_low):
            score += 2.0

        ranked.append(
            {
                "chunk_id": r["id"],
                "document_id": r["document_id"],
                "filename": ready_doc_map[r["document_id"]].filename if r["document_id"] in ready_doc_map else "Document",
                "page_number": r["page_number"],
                "chunk_type": r["chunk_type"],
                "section_title": r["section_title"],
                "content": r["content"],
                "parent_context": r["parent_context"],
                "bbox": json.loads(r["bbox_json"]) if r["bbox_json"] else [0.04, 0.04, 0.96, 0.5],
                "anchor": r["anchor"],
                "matched_terms": matched_terms,
                "term_coverage": round(term_cov, 3),
                "score": round(score, 3),
            }
        )

    ranked.sort(key=lambda x: x["score"], reverse=True)

    # Honest no-answer gate: require meaningful term match & confidence
    top_cov = max((x["term_coverage"] for x in ranked), default=0.0)
    top_score = ranked[0]["score"] if ranked else 0.0
    distinct_matched = set()
    for x in ranked[:6]:
        distinct_matched.update(x["matched_terms"])

    # If fewer than 2 content terms match (when query has >=3 terms) or top coverage < 0.25, refuse cleanly
    if not ranked or (len(terms) >= 3 and len(distinct_matched) < 2 and top_cov < 0.4) or top_score < 1.8:
        result = {
            "answer": "Not found in the indexed documents.",
            "found": False,
            "citations": [],
            "roles_summary": [],
            "index_revision": workspace.index_revision,
        }
        query_cache.set(cache_key, result)
        return {
            **result,
            "cache_status": "MISS",
            "cache_key": {
                "firm_id": firm_id,
                "workspace_id": workspace.id,
                "user_id": user_id,
                "document_filter": document_id,
                "index_revision": workspace.index_revision,
                "config_version": settings.RETRIEVAL_CONFIG_VERSION,
            },
        }

    # Select diverse top citations: best chunk per relevant doc first (up to 4 docs), then highest remaining
    selected: list[dict[str, Any]] = []
    seen_chunk_ids: set[int] = set()
    seen_docs: set[int] = set()
    for item in ranked:
        if item["document_id"] not in seen_docs and item["score"] >= ranked[0]["score"] * 0.42:
            selected.append(item)
            seen_chunk_ids.add(item["chunk_id"])
            seen_docs.add(item["document_id"])
            if len(selected) >= 4:
                break
    for item in ranked:
        if len(selected) >= 6:
            break
        if item["chunk_id"] not in seen_chunk_ids and item["score"] >= ranked[0]["score"] * 0.42:
            selected.append(item)
            seen_chunk_ids.add(item["chunk_id"])

    # Fetch structured extractions for cited documents to preserve strict role separation
    cited_doc_ids = {c["document_id"] for c in selected}
    ext_rows = db.execute(
        select(Document, InvoiceExtraction)
        .join(InvoiceExtraction, InvoiceExtraction.document_id == Document.id)
        .where(Document.id.in_(cited_doc_ids))
    ).all()
    roles_summary = _extract_role_summary(ext_rows, cited_doc_ids)

    # Compose grounded extractive answer
    answer_lines: list[str] = ["Based on the indexed documents in this workspace:"]
    for idx, c in enumerate(selected[:4], start=1):
        focused = _extract_focused_sentences(c["content"], terms, max_sentences=3)
        answer_lines.append(f"[{idx}] {c['filename']} (Page {c['page_number']}, {c['section_title']}): {focused}")

    if roles_summary:
        answer_lines.append("\nExtracted Entity Roles (kept strictly distinct):")
        answer_lines.extend(roles_summary)

    # Conflict / override detection across top citations
    combined_cited = " ".join(c["content"].lower() for c in selected)
    if ("overrides" in combined_cited or "does not change" in combined_cited or "does not state" in combined_cited) and len(selected) >= 2:
        answer_lines.append(
            "\nPrecedence / Conflict Note: The cited documents include both an operational notice/general rule and a specific overriding clause; "
            "compare the citations above (signed schedule / specific clause takes precedence over general deadlines or notices)."
        )

    result = {
        "answer": "\n".join(answer_lines),
        "found": True,
        "citations": selected,
        "roles_summary": roles_summary,
        "index_revision": workspace.index_revision,
    }
    query_cache.set(cache_key, result)
    return {
        **result,
        "cache_status": "MISS",
        "cache_key": {
            "firm_id": firm_id,
            "workspace_id": workspace.id,
            "user_id": user_id,
            "document_filter": document_id,
            "index_revision": workspace.index_revision,
            "config_version": settings.RETRIEVAL_CONFIG_VERSION,
        },
    }
