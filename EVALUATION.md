# PracticeDesk Evaluation Report

Automated evaluation executed directly against the real FastAPI endpoints, SQLite + FTS5 database, background worker pool, PyMuPDF/pdfplumber/Tesseract extraction pipeline, and supplied `UBI_SDE_Dense_Demo_Fixtures`.

| # | Check | Input | Expected Result | Observed Result | Status | Notes |
|---|---|---|---|---|---|---|
| 1 | Selectable-text invoice extraction | 01_text_invoice.pdf | Ready, 3 line items, total 11890.0 | status=Ready, items=3, total=11890.0 | **PASS** | None |
| 2 | Scanned invoice & annotation flagging | 03_scanned_invoice.png | Ready, mismatch reported, flagged region | status=Ready, recon=mismatch, flags=2 | **PASS** | None |
| 3 | Dense table extraction (173-row register) | 04_GST_sectionwise_invoice_register.pdf | Ready, 173 rows extracted | status=Ready, rows=173 | **PASS** | None |
| 4 | Long agreement clause retrieval (Page 13) | What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it? | 14 calendar days cited from Page 13 + notice distinction | found=True, page13_cited=True, cache=MISS | **PASS** | None |
| 5 | Honest no-answer behavior | What is the customs brokerage penalty in Singapore in USD? | Not found in the indexed documents. | Not found in the indexed documents. | **PASS** | None |
| 6 | Existing Ready search during new upload | Query Cedar while Pine uploads mixed PDF | Upload 202 + Cedar query returns Ready answer | upload=202, query=200, found=True | **PASS** | None |
| 7 | Content-based SHA-256 deduplication | Re-upload 01_text_invoice.pdf bytes under new name | deduplicated=True, doc_id=1 | deduplicated=True, doc_id=1 | **PASS** | None |
| 8 | Same filename with different content | 01_text_invoice.pdf with footwear bytes | deduplicated=False, new doc_id | deduplicated=False, doc_id=7 | **PASS** | None |
| 9 | Damaged PDF failure isolation | corrupted_invoice_expected_failure.pdf | Failed in extraction without disrupting queue | status=Failed, stage=failed_extraction | **PASS** | None |
| 10 | Safe transient failure retry | 02_credit_note_with_original_reference.pdf (simulate_transient_error=true) | Failed on attempt 1 -> Ready on retry attempt 2 | attempt1=Failed, attempt2=Ready (attempts=2) | **PASS** | None |
| 11 | Repeat-query cache reuse | Repeat 'What is the claim deadline for a delayed...' | cache_status=HIT | cache_status=HIT | **PASS** | None |
| 12 | Cache invalidation after new document indexed | Re-query Cedar after index_revision bump | cache_status=MISS | cache_status=MISS, rev=4 | **PASS** | None |
| 13 | Juniper vs Meridian workspace-specific steel answers | Steel question in Juniper vs Meridian | Juniper=Northforge/Cedarline; Meridian=Rivetlane(supplier)+Arcbeam(mfg) | juniper_ok=True, meridian_ok=True | **PASS** | None |
| 14 | Same-firm unassigned member access denial | GET Juniper docs as unassigned@apexledger.demo | HTTP 403 Forbidden | HTTP 403 | **PASS** | None |
| 15 | Cross-firm access denial | GET Firm 1 Juniper docs as owner@harbortax.demo | HTTP 403 Forbidden | HTTP 403 | **PASS** | None |
| 16 | Cross-firm query isolation during active upload | Firm 1 queries Juniper while Firm 2 uploads to Pine | Firm 2 upload 202 + Firm 1 query 200 | upload=202, query=200 | **PASS** | None |

## Known Limitations & Next Improvements
1. **OCR on cursive/overlapping handwriting**: Blue-ink handwritten annotations overlapping printed lines (e.g., Page 1 of `02_timber_handwritten_scan.pdf`) can exhibit partial recognition (`Recheck freg`). PracticeDesk mitigates this by isolating blue ink channels, flagging all handwritten/low-confidence regions (`needs_manual_review=True`) with exact bounding boxes, and never inventing illegible marks.
2. **Single-node SQLite & local filesystem**: Suitable for prototype deployment; horizontal scaling to multiple API/worker pods requires migrating to PostgreSQL, S3-compatible object storage, and Redis/SQS queues (documented in `HLD/ARCHITECTURE.md`).
3. **Extractive Q&A without external LLM**: Answers are strictly grounded extractive syntheses over ranked FTS5 + phrase-reranked passages; complex multi-hop arithmetic aggregations across dozens of invoices would benefit from an optional SQL-over-line-items or sandboxed LLM synthesis layer.

## How to Reproduce
```bash
python3 -m scripts.run_evaluation
pytest -v
```
