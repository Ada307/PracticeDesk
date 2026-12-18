import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pdfplumber
import pymupdf
import pytesseract
from PIL import Image, ImageOps
from pytesseract import Output

from app.config import settings

ALLOWED_EXTS = {".pdf", ".png", ".jpg", ".jpeg"}


class ExtractionError(Exception):
    def __init__(self, message: str, stage: str = "failed_extraction"):
        super().__init__(message)
        self.stage = stage


def validate_upload_bytes(filename: str, data: bytes) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"Unsupported file type '{ext}'. Allowed: PDF, PNG, JPEG.")
    if not data:
        raise ValueError("Uploaded file is empty.")
    if len(data) > settings.MAX_FILE_SIZE_BYTES:
        raise ValueError(f"File exceeds maximum size limit of {settings.MAX_FILE_SIZE_MB} MB.")

    if ext == ".pdf" and not data.lstrip()[:5].startswith(b"%PDF-"):
        raise ValueError("File extension is .pdf but content does not have a valid PDF header.")
    if ext == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("File extension is .png but content is not a valid PNG image.")
    if ext in (".jpg", ".jpeg") and not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("File extension is JPEG but content is not a valid JPEG image.")
    return ext


def _parse_number(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = raw.strip().replace(",", "").replace("INR", "").replace("₹", "").replace("$", "").strip()
    if not s or s in ("-", "—", "N/A", "NA"):
        return None
    m = re.match(r"^(-?\d+(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _normalize_gstin_ocr(token: str) -> tuple[str, bool]:
    """Apply standard 15-char GSTIN positional OCR disambiguation when unambiguous."""
    cleaned = re.sub(r"[^A-Za-z0-9\-]", "", token.upper())
    if len(cleaned) != 15 or "-" in cleaned:
        return cleaned, False
    # Standard 15-char GSTIN: 2 digits, 5 letters, 4 digits, 1 letter, 1 alnum, 'Z', 1 alnum
    chars = list(cleaned)
    d_map = {"O": "0", "Q": "0", "D": "0", "S": "5", "I": "1", "L": "1", "B": "8", "Z": "2"}
    a_map = {"0": "O", "1": "I", "4": "A", "5": "S", "8": "B"}
    changed = False
    for idx in (0, 1, 7, 8, 9, 10):
        if chars[idx] in d_map:
            chars[idx] = d_map[chars[idx]]
            changed = True
    for idx in (2, 3, 4, 5, 6, 11):
        if chars[idx] in a_map:
            chars[idx] = a_map[chars[idx]]
            changed = True
    if chars[13] in ("2", "7"):
        chars[13] = "Z"
        changed = True
    candidate = "".join(chars)
    if re.match(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$", candidate):
        return candidate, changed
    return cleaned, False


def _detect_and_ocr_blue_annotations(img_rgb: Image.Image, page_num: int, doc_id: int) -> list[dict[str, Any]]:
    """Detect colored/blue handwritten ink clusters and OCR or flag them without guessing."""
    arr = np.asarray(img_rgb.convert("RGB"), dtype=np.int16)
    h, w, _ = arr.shape
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    blue_mask = (b - np.maximum(r, g) > 22) & (b > 70)
    ys, xs = np.where(blue_mask)
    if len(xs) < 40:
        return []

    # Group pixels into coarse grid cells (40x25 px) to separate distinct annotations
    cell_h, cell_w = max(24, h // 40), max(24, w // 30)
    grid = np.zeros((h // cell_h + 2, w // cell_w + 2), dtype=bool)
    grid[ys // cell_h, xs // cell_w] = True

    visited = np.zeros_like(grid)
    regions: list[tuple[int, int, int, int, int]] = []
    gh, gw = grid.shape
    for gy in range(gh):
        for gx in range(gw):
            if grid[gy, gx] and not visited[gy, gx]:
                stack = [(gy, gx)]
                visited[gy, gx] = True
                cells = []
                while stack:
                    cy, cx = stack.pop()
                    cells.append((cy, cx))
                    for dy in (-1, 0, 1):
                        for dx in (-1, 0, 1):
                            ny, nx = cy + dy, cx + dx
                            if 0 <= ny < gh and 0 <= nx < gw and grid[ny, nx] and not visited[ny, nx]:
                                visited[ny, nx] = True
                                stack.append((ny, nx))
                min_cy = min(c[0] for c in cells)
                max_cy = max(c[0] for c in cells)
                min_cx = min(c[1] for c in cells)
                max_cx = max(c[1] for c in cells)
                x0 = max(0, min_cx * cell_w - 14)
                y0 = max(0, min_cy * cell_h - 14)
                x1 = min(w, (max_cx + 1) * cell_w + 14)
                y1 = min(h, (max_cy + 1) * cell_h + 14)
                pix_count = int(blue_mask[y0:y1, x0:x1].sum())
                if pix_count >= 45 and (x1 - x0) >= 20 and (y1 - y0) >= 10:
                    regions.append((x0, y0, x1, y1, pix_count))

    annotations: list[dict[str, Any]] = []
    for idx, (x0, y0, x1, y1, _cnt) in enumerate(regions):
        # Isolate only blue-ish ink over white background so printed text overlap doesn't confuse OCR
        sub_mask = blue_mask[y0:y1, x0:x1]
        clean_crop_arr = np.full((y1 - y0, x1 - x0), 255, dtype=np.uint8)
        clean_crop_arr[sub_mask] = 20
        crop_img = Image.fromarray(clean_crop_arr, mode="L")
        # Try small deskew angles (-6, 0, 6) and pick highest confidence readable output
        best_text = ""
        best_conf = 0.0
        for angle in (0, -6, 6):
            test_img = crop_img.rotate(angle, expand=True, fillcolor=255) if angle else crop_img
            try:
                data = pytesseract.image_to_data(
                    test_img,
                    config="--psm 6",
                    timeout=min(10, settings.OCR_TIMEOUT_SEC),
                    output_type=Output.DICT,
                )
            except Exception:
                continue
            words = []
            confs = []
            for t, c in zip(data.get("text", []), data.get("conf", [])):
                t_s = (t or "").strip()
                try:
                    c_val = float(c)
                except Exception:
                    c_val = -1.0
                if t_s and c_val >= 0:
                    words.append(t_s)
                    confs.append(c_val)
            if words:
                mean_conf = sum(confs) / len(confs)
                txt = " ".join(words)
                if mean_conf > best_conf and len(re.sub(r"[^A-Za-z0-9]", "", txt)) >= 3:
                    best_conf = mean_conf
                    best_text = txt

        norm_bbox = [round(x0 / w, 4), round(y0 / h, 4), round(x1 / w, 4), round(y1 / h, 4)]
        is_legible = best_conf >= 42.0 and len(best_text) >= 4
        annotations.append(
            {
                "document_id": doc_id,
                "page": page_num,
                "bbox": norm_bbox,
                "anchor": f"p{page_num}:ink-{idx+1}",
                "text": best_text if is_legible else "[Illegible or ambiguous handwritten mark - manual review required]",
                "confidence": round(best_conf, 1),
                "legible": is_legible,
                "needs_manual_review": True,
                "reason": "Handwritten blue-ink annotation detected" if is_legible else "Ambiguous or struck-out handwritten mark; cannot transcribe reliably",
            }
        )
    return annotations


def _ocr_pil_image(img: Image.Image, page_num: int, doc_id: int) -> dict[str, Any]:
    img = ImageOps.exif_transpose(img).convert("RGB")
    rotation_applied = 0
    try:
        osd = pytesseract.image_to_osd(img, timeout=min(10, settings.OCR_TIMEOUT_SEC))
        m = re.search(r"Rotate:\s*(\d+)", osd)
        if m:
            rot = int(m.group(1))
            if rot in (90, 180, 270):
                img = img.rotate(-rot, expand=True)
                rotation_applied = rot
    except Exception:
        pass

    w, h = img.size
    gray = ImageOps.grayscale(img)
    try:
        data = pytesseract.image_to_data(
            gray,
            config="--psm 6",
            timeout=settings.OCR_TIMEOUT_SEC,
            output_type=Output.DICT,
        )
    except Exception as exc:
        raise ExtractionError(f"OCR failed on page {page_num}: {exc}", stage="failed_extraction")

    # Reconstruct lines in reading order with normalized bboxes
    lines_map: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    n = len(data.get("text", []))
    low_conf_words = 0
    total_words = 0
    for i in range(n):
        word = (data["text"][i] or "").strip()
        if not word:
            continue
        try:
            conf = float(data["conf"][i])
        except Exception:
            conf = 0.0
        total_words += 1
        if conf < 55:
            low_conf_words += 1
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        x0 = data["left"][i]
        y0 = data["top"][i]
        x1 = x0 + data["width"][i]
        y1 = y0 + data["height"][i]
        lines_map.setdefault(key, []).append({"word": word, "conf": conf, "x0": x0, "y0": y0, "x1": x1, "y1": y1})

    blocks = []
    text_lines = []
    for key in sorted(lines_map.keys()):
        items = sorted(lines_map[key], key=lambda d: d["x0"])
        line_str = " ".join(d["word"] for d in items)
        lx0 = min(d["x0"] for d in items) / w
        ly0 = min(d["y0"] for d in items) / h
        lx1 = max(d["x1"] for d in items) / w
        ly1 = max(d["y1"] for d in items) / h
        avg_conf = sum(d["conf"] for d in items) / len(items)
        blocks.append(
            {
                "text": line_str,
                "bbox": [round(lx0, 4), round(ly0, 4), round(lx1, 4), round(ly1, 4)],
                "confidence": round(avg_conf, 1),
            }
        )
        text_lines.append(line_str)

    handwritten_flags = _detect_and_ocr_blue_annotations(img, page_num, doc_id)
    for hw in handwritten_flags:
        if hw["legible"] and hw["text"].lower() not in "\n".join(text_lines).lower():
            text_lines.append(f"[Handwritten note] {hw['text']}")

    if total_words > 0 and (low_conf_words / total_words) > 0.45 and not handwritten_flags:
        handwritten_flags.append(
            {
                "document_id": doc_id,
                "page": page_num,
                "bbox": [0.05, 0.05, 0.95, 0.95],
                "anchor": f"p{page_num}:low-conf",
                "text": "High proportion of low-confidence OCR tokens on this page",
                "confidence": 0.0,
                "legible": False,
                "needs_manual_review": True,
                "reason": "Low OCR confidence across page; verify manually against rendered image",
            }
        )

    return {
        "width": float(w),
        "height": float(h),
        "rotation_applied": rotation_applied,
        "transcription": "\n".join(text_lines),
        "blocks": blocks,
        "flagged_regions": handwritten_flags,
        "oriented_rgb": img,
    }


def _extract_pdf_text_page(page: pymupdf.Page, plumber_page: Any, page_num: int, doc_id: int) -> dict[str, Any]:
    rect = page.rect
    w, h = float(rect.width), float(rect.height)
    raw_dict = page.get_text("dict", sort=True)
    blocks_out: list[dict[str, Any]] = []
    lines_out: list[str] = []

    for blk in raw_dict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines", []):
            spans = line.get("spans", [])
            line_text = "".join(sp.get("text", "") for sp in spans).strip()
            if not line_text:
                continue
            bx0, by0, bx1, by1 = line["bbox"]
            blocks_out.append(
                {
                    "text": line_text,
                    "bbox": [round(bx0 / w, 4), round(by0 / h, 4), round(bx1 / w, 4), round(by1 / h, 4)],
                    "confidence": 100.0,
                }
            )
            lines_out.append(line_text)

    tables_out: list[dict[str, Any]] = []
    if plumber_page is not None:
        try:
            for t_idx, tbl in enumerate(plumber_page.find_tables()):
                rows = tbl.extract() or []
                clean_rows = [[(c or "").replace("\n", " ").strip() for c in r] for r in rows if any(r)]
                if len(clean_rows) >= 2:
                    tx0, ty0, tx1, ty1 = tbl.bbox
                    tables_out.append(
                        {
                            "table_index": t_idx,
                            "bbox": [round(tx0 / w, 4), round(ty0 / h, 4), round(tx1 / w, 4), round(ty1 / h, 4)],
                            "headers": clean_rows[0],
                            "rows": clean_rows[1:],
                        }
                    )
        except Exception:
            pass

    if not tables_out or all(len(t["headers"]) <= 1 for t in tables_out):
        fitz_tables_out = []
        try:
            fitz_tabs = page.find_tables()
            for t_idx, tbl in enumerate(fitz_tabs.tables):
                rows = tbl.extract() or []
                clean_rows = [[(c or "").replace("\n", " ").strip() for c in r] for r in rows if any(r)]
                if len(clean_rows) >= 2 and len(clean_rows[0]) > 1:
                    tx0, ty0, tx1, ty1 = tbl.bbox
                    fitz_tables_out.append(
                        {
                            "table_index": t_idx,
                            "bbox": [round(tx0 / w, 4), round(ty0 / h, 4), round(tx1 / w, 4), round(ty1 / h, 4)],
                            "headers": clean_rows[0],
                            "rows": clean_rows[1:],
                        }
                    )
        except Exception:
            pass
        if fitz_tables_out:
            tables_out = fitz_tables_out

    return {
        "width": w,
        "height": h,
        "transcription": "\n".join(lines_out),
        "blocks": blocks_out,
        "tables": tables_out,
    }


def _parse_invoice_and_entities(doc_id: int, filename: str, pages: list[dict[str, Any]]) -> tuple[str, dict[str, Any], list[str]]:
    full_text = "\n\n".join(p["transcription"] for p in pages)
    lower = full_text.lower()

    if len(pages) >= 8 and ("agreement" in lower or "operative requirement" in lower):
        doc_type = "agreement"
    elif "gst registration" in lower or "registrant profile" in lower:
        doc_type = "certificate"
    elif "credit note" in lower or "goods return" in lower:
        doc_type = "credit_note"
    elif "gst section-wise invoice register" in lower or ("register" in lower and sum(len(t.get("rows", [])) for p in pages for t in p.get("tables", [])) > 30):
        doc_type = "register"
    elif "incident notice" in lower or "service notice" in lower:
        doc_type = "notice"
    elif any(k in lower for k in ("invoice", "amount due", "printed total", "billed from", "bill to")):
        doc_type = "invoice"
    else:
        doc_type = "general"

    warnings: list[str] = []
    structured: dict[str, Any] = {
        "document_id": doc_id,
        "filename": filename,
        "document_type": doc_type,
        "vendor": None,
        "bill_to": None,
        "manufacturer": None,
        "registrant": None,
        "invoice_number": None,
        "original_invoice_ref": None,
        "date": None,
        "currency": None,
        "gstins": [],
        "line_items": [],
        "subtotal": None,
        "tax_amount": None,
        "handling_amount": None,
        "reported_total": None,
        "computed_line_sum": None,
        "reconciliation_status": "not_applicable",
        "flagged_regions": [],
    }

    def find_anchor(pattern: str, page_hint: int | None = None) -> dict[str, Any] | None:
        for p in pages:
            if page_hint and p["page_number"] != page_hint:
                continue
            for blk in p.get("blocks", []):
                if re.search(pattern, blk["text"], re.IGNORECASE):
                    return {
                        "document_id": doc_id,
                        "page": p["page_number"],
                        "bbox": blk["bbox"],
                        "anchor": blk["text"][:100],
                    }
        return None

    # Currency
    cur_m = re.search(r"\b(INR|USD|EUR|GBP)\b", full_text)
    if cur_m:
        structured["currency"] = {"value": cur_m.group(1), "source": find_anchor(cur_m.group(1))}

    # Invoice / Document number
    for pat in [
        r"Document no\.?:\s*([A-Z0-9][A-Z0-9\-/]+)",
        r"(?:INVOICE|CREDIT NOTE)\s+([A-Z0-9][A-Z0-9\-/]+)",
    ]:
        m = re.search(pat, full_text, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if val.lower() not in ("no.", "number", "date", "currency", "sample"):
                structured["invoice_number"] = {"value": val, "source": find_anchor(re.escape(val))}
                break

    # Original invoice ref
    orig_m = re.search(r"PO\s*/\s*Original invoice:\s*([A-Z0-9\-/]+)", full_text, re.IGNORECASE)
    if orig_m:
        val = orig_m.group(1).strip()
        structured["original_invoice_ref"] = {"value": val, "source": find_anchor(re.escape(val))}

    # Date
    date_m = re.search(r"(\d{1,2}\s+(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\s+\d{4}|\d{2}/\d{2}/\d{4})", full_text, re.IGNORECASE)
    if date_m:
        val = date_m.group(1).strip()
        structured["date"] = {"value": val, "source": find_anchor(re.escape(val))}

    # Section-aware party & GSTIN extraction
    current_section = "header"
    seen_gstins: set[tuple[str, str]] = set()
    for p in pages:
        for blk in p.get("blocks", []):
            txt = blk["text"].strip()
            low = txt.lower()
            if "supplier" in low or "billed from" in low:
                current_section = "supplier"
            elif "buyer" in low or "bill to" in low:
                current_section = "buyer"
            elif "consignee" in low or "ship to" in low:
                current_section = "consignee"
            elif "registrant profile" in low:
                current_section = "registrant"

            # Legal name / party name
            if low.startswith("legal name:"):
                name = txt.split(":", 1)[1].strip()
                # Strip trailing column noise like "Document no.: CT-205" if OCR merged two columns
                name = re.split(r"\s+(?:Document no|PO /|Ack /|Delivery note|Terms|Reverse charge)\b", name, maxsplit=1)[0].strip()
                src = {"document_id": doc_id, "page": p["page_number"], "bbox": blk["bbox"], "anchor": txt[:100]}
                if (doc_type == "certificate" or current_section == "registrant") and not structured["registrant"]:
                    structured["registrant"] = {"value": name, "source": src}
                elif not structured["vendor"]:
                    structured["vendor"] = {"value": name, "source": src}
            elif low.startswith("name:") and current_section == "buyer" and not structured["bill_to"]:
                name = txt.split(":", 1)[1].strip()
                name = re.split(r"\s+(?:Location|Manufacturer|Reference|Accounts)\b", name, maxsplit=1)[0].strip()
                structured["bill_to"] = {
                    "value": name,
                    "source": {"document_id": doc_id, "page": p["page_number"], "bbox": blk["bbox"], "anchor": txt[:100]},
                }
            elif "manufacturer:" in low and not structured["manufacturer"]:
                m_mfg = re.search(r"Manufacturer:\s*(.+)", txt, re.IGNORECASE)
                if m_mfg:
                    name = re.split(r"\s+(?:Reference|Location|Accounts)\b", m_mfg.group(1), maxsplit=1)[0].strip()
                    structured["manufacturer"] = {
                        "value": name,
                        "source": {"document_id": doc_id, "page": p["page_number"], "bbox": blk["bbox"], "anchor": txt[:100]},
                    }

            # GSTIN extraction
            g_m = re.search(r"GSTIN(?:\s+sample)?\s*[:\-]?\s*([A-Z0-9\-]{8,24})", txt, re.IGNORECASE)
            if g_m:
                raw_g = g_m.group(1).strip()
                norm_g, adjusted = _normalize_gstin_ocr(raw_g)
                role = "registrant" if doc_type == "certificate" else (
                    "buyer" if "buyer" in raw_g.lower() or current_section == "buyer" else "supplier"
                )
                key = (role, norm_g)
                if key not in seen_gstins:
                    seen_gstins.add(key)
                    entry = {
                        "role": role,
                        "value": norm_g,
                        "source": {"document_id": doc_id, "page": p["page_number"], "bbox": blk["bbox"], "anchor": txt[:100]},
                    }
                    if adjusted:
                        entry["raw_ocr_value"] = raw_g
                        warnings.append(f"Page {p['page_number']}: Normalized OCR GSTIN '{raw_g}' -> '{norm_g}' via standard 15-char format check.")
                    structured["gstins"].append(entry)

    # Fallback vendor/bill_to for simple two-column headers (like Northbay Supplies / Quartz Paper Co.)
    if not structured["vendor"] or not structured["bill_to"]:
        p1_lines = pages[0]["transcription"].splitlines() if pages else []
        for idx, line in enumerate(p1_lines):
            if "supplier" in line.lower() and "bill to" in line.lower() and idx + 1 < len(p1_lines):
                # Look at blocks on same row band on page 1
                blocks = pages[0].get("blocks", [])
                sup_blk = next((b for b in blocks if "supplier" in b["text"].lower()), None)
                if sup_blk:
                    sy = sup_blk["bbox"][1]
                    below = [b for b in blocks if sy < b["bbox"][1] < sy + 0.06]
                    left = [b for b in below if b["bbox"][0] < 0.45]
                    right = [b for b in below if b["bbox"][0] >= 0.45]
                    if left and not structured["vendor"]:
                        structured["vendor"] = {"value": left[0]["text"], "source": {"document_id": doc_id, "page": 1, "bbox": left[0]["bbox"], "anchor": left[0]["text"]}}
                    if right and not structured["bill_to"]:
                        structured["bill_to"] = {"value": right[0]["text"], "source": {"document_id": doc_id, "page": 1, "bbox": right[0]["bbox"], "anchor": right[0]["text"]}}
                break

    # Extract line items from tables first, then fallback to regex row parsing for OCR/borderless tables
    for p in pages:
        pno = p["page_number"]
        for tbl in p.get("tables", []):
            headers = [h.lower() for h in tbl.get("headers", [])]
            if not headers:
                continue
            is_invoice_tbl = any("description" in h or "goods" in h or "sku" in h for h in headers)
            is_register_tbl = any("counterparty" in h for h in headers) and any("taxable" in h for h in headers)
            if is_invoice_tbl:
                for r_idx, row in enumerate(tbl.get("rows", [])):
                    if len(row) < 3:
                        continue
                    row_map = {headers[i]: row[i] for i in range(min(len(headers), len(row)))}
                    desc = next((v for k, v in row_map.items() if "description" in k or "goods" in k), row[0])
                    sku = next((v for k, v in row_map.items() if "sku" in k), None)
                    hsn = next((v for k, v in row_map.items() if "hsn" in k), None)
                    qty_raw = next((v for k, v in row_map.items() if "qty" in k), None)
                    rate_raw = next((v for k, v in row_map.items() if "rate" in k or "unit price" in k), None)
                    amt_raw = next((v for k, v in row_map.items() if "taxable" in k or "amount" in k), row[-1])
                    if not desc or desc.lower().startswith("net taxable"):
                        continue
                    structured["line_items"].append(
                        {
                            "sku": sku or None,
                            "description": desc,
                            "hsn": hsn or None,
                            "quantity": _parse_number(qty_raw),
                            "quantity_raw": qty_raw,
                            "unit_price": _parse_number(rate_raw),
                            "amount": _parse_number(amt_raw),
                            "source": {"document_id": doc_id, "page": pno, "bbox": tbl["bbox"], "anchor": f"{sku or desc[:30]} | {amt_raw}"},
                        }
                    )
            elif is_register_tbl:
                for row in tbl.get("rows", []):
                    if len(row) >= 10:
                        structured["line_items"].append(
                            {
                                "sku": row[0],
                                "section": row[1],
                                "description": f"{row[1]} | {row[3]} | {row[6]}",
                                "gstin": row[4],
                                "quantity": None,
                                "unit_price": _parse_number(row[9]),
                                "tax_amount": _parse_number(row[10]),
                                "amount": _parse_number(row[11]),
                                "source": {"document_id": doc_id, "page": pno, "bbox": tbl["bbox"], "anchor": f"Row {row[0]} {row[6]}"},
                            }
                        )

    if not structured["line_items"] and doc_type in ("invoice", "credit_note"):
        # OCR / borderless table row fallback
        row_pat_sku = re.compile(r"^([A-Z0-9]{1,5}-\d{2,4})\s+(.+?)\s+(\d{4})\s+(\S+\s*[A-Za-z]+)\s+(-?[\d,]+\.\d{2})\s+(\d+%)\s+(-?[\d,]+\.\d{2})$")
        row_pat_simple = re.compile(r"^([A-Za-z][A-Za-z0-9\s/\-\(\)]+?)\s+(-?\d+(?:\.\d+)?)\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$")
        for p in pages:
            pno = p["page_number"]
            for blk in p.get("blocks", []):
                txt = blk["text"].strip()
                m1 = row_pat_sku.match(txt)
                if m1:
                    sku, desc, hsn, qty_raw, rate_raw, _gst, amt_raw = m1.groups()
                    structured["line_items"].append(
                        {
                            "sku": sku,
                            "description": desc,
                            "hsn": hsn,
                            "quantity": _parse_number(qty_raw),
                            "quantity_raw": qty_raw,
                            "unit_price": _parse_number(rate_raw),
                            "amount": _parse_number(amt_raw),
                            "source": {"document_id": doc_id, "page": pno, "bbox": blk["bbox"], "anchor": txt[:100]},
                        }
                    )
                    continue
                m2 = row_pat_simple.match(txt)
                if m2 and not any(w in txt.lower() for w in ("total", "subtotal", "handling", "amount due", "gst")):
                    desc, qty_raw, rate_raw, amt_raw = m2.groups()
                    structured["line_items"].append(
                        {
                            "sku": None,
                            "description": desc.strip(),
                            "hsn": None,
                            "quantity": _parse_number(qty_raw),
                            "quantity_raw": qty_raw,
                            "unit_price": _parse_number(rate_raw),
                            "amount": _parse_number(amt_raw),
                            "source": {"document_id": doc_id, "page": pno, "bbox": blk["bbox"], "anchor": txt[:100]},
                        }
                    )

    # Extract summary totals
    for p in pages:
        pno = p["page_number"]
        for blk in p.get("blocks", []):
            txt = blk["text"].strip()
            low = txt.lower()
            src = {"document_id": doc_id, "page": pno, "bbox": blk["bbox"], "anchor": txt[:100]}
            m_num = re.search(r"(-?[\d,]+\.\d{2})\s*$", txt)
            if not m_num:
                continue
            val = _parse_number(m_num.group(1))
            if val is None:
                continue
            if "net taxable value" in low or low.startswith("subtotal"):
                structured["subtotal"] = {"value": val, "source": src}
            elif "igst on taxable" in low or low.startswith("tax:") or low.startswith("gst:"):
                structured["tax_amount"] = {"value": val, "source": src}
            elif low.startswith("handling"):
                structured["handling_amount"] = {"value": val, "source": src}
            elif any(k in low for k in ("amount due as printed", "amount due:", "printed total:", "grand total:")):
                structured["reported_total"] = {"value": val, "source": src}

    # Reconciliation checks (never silently correct!)
    if structured["line_items"] and doc_type in ("invoice", "credit_note"):
        line_amounts = [it["amount"] for it in structured["line_items"] if it.get("amount") is not None]
        if line_amounts:
            line_sum = round(sum(line_amounts), 2)
            structured["computed_line_sum"] = line_sum
            sub_val = structured["subtotal"]["value"] if structured["subtotal"] else None
            tax_val = structured["tax_amount"]["value"] if structured["tax_amount"] else 0.0
            hand_val = structured["handling_amount"]["value"] if structured["handling_amount"] else 0.0
            rep_val = structured["reported_total"]["value"] if structured["reported_total"] else None

            expected_total = round((sub_val if sub_val is not None else line_sum) + tax_val + hand_val, 2)
            mismatches = []
            if sub_val is not None and abs(line_sum - sub_val) > 0.05:
                mismatches.append(f"Extracted line sum ({line_sum:,.2f}) differs from printed subtotal ({sub_val:,.2f}).")
            if rep_val is not None and abs(expected_total - rep_val) > 0.05:
                mismatches.append(
                    f"Computed total ({expected_total:,.2f} = base {sub_val if sub_val is not None else line_sum:,.2f} + tax {tax_val:,.2f} + handling {hand_val:,.2f}) "
                    f"mismatches printed total ({rep_val:,.2f}) by {rep_val - expected_total:+,.2f}."
                )
            if mismatches:
                structured["reconciliation_status"] = "mismatch"
                warnings.extend(mismatches)
            elif rep_val is not None:
                structured["reconciliation_status"] = "matched"

    # Collect flagged regions across pages
    for p in pages:
        for fr in p.get("flagged_regions", []):
            structured["flagged_regions"].append(fr)
            warnings.append(f"Page {p['page_number']} ({fr['anchor']}): {fr['reason']} -> {fr['text']}")

    return doc_type, structured, warnings


def extract_document(file_path: Path, file_ext: str, doc_id: int, renders_dir: Path) -> dict[str, Any]:
    renders_dir.mkdir(parents=True, exist_ok=True)
    pages_out: list[dict[str, Any]] = []

    if file_ext == ".pdf":
        try:
            pdf_doc = pymupdf.open(str(file_path))
        except Exception as exc:
            raise ExtractionError(f"Damaged or unreadable PDF: {exc}", stage="failed_extraction")
        try:
            if pdf_doc.page_count == 0:
                raise ExtractionError("PDF contains zero pages.", stage="failed_extraction")
            if pdf_doc.page_count > settings.MAX_PAGES_PER_PDF:
                raise ExtractionError(
                    f"PDF has {pdf_doc.page_count} pages, exceeding limit of {settings.MAX_PAGES_PER_PDF}.",
                    stage="failed_extraction",
                )
            try:
                plumber_doc = pdfplumber.open(str(file_path))
            except Exception:
                plumber_doc = None

            for idx in range(pdf_doc.page_count):
                pno = idx + 1
                page = pdf_doc[idx]
                plumber_page = plumber_doc.pages[idx] if plumber_doc and idx < len(plumber_doc.pages) else None
                raw_text = page.get_text("text") or ""
                alpha_count = sum(1 for ch in raw_text if ch.isalnum())

                render_rel = f"doc_{doc_id}_p{pno}.png"
                render_abs = renders_dir / render_rel

                if alpha_count >= 60:
                    text_res = _extract_pdf_text_page(page, plumber_page, pno, doc_id)
                    pix = page.get_pixmap(dpi=160)
                    pix.save(str(render_abs))
                    pages_out.append(
                        {
                            "page_number": pno,
                            "extraction_method": "pymupdf_text",
                            "width": text_res["width"],
                            "height": text_res["height"],
                            "rotation_applied": 0,
                            "transcription": text_res["transcription"],
                            "blocks": text_res["blocks"],
                            "tables": text_res["tables"],
                            "flagged_regions": [],
                            "render_relpath": render_rel,
                        }
                    )
                else:
                    pix = page.get_pixmap(dpi=250)
                    pil_img = Image.open(io.BytesIO(pix.tobytes("png")))
                    ocr_res = _ocr_pil_image(pil_img, pno, doc_id)
                    ocr_res["oriented_rgb"].save(str(render_abs))
                    pages_out.append(
                        {
                            "page_number": pno,
                            "extraction_method": "ocr",
                            "width": ocr_res["width"],
                            "height": ocr_res["height"],
                            "rotation_applied": ocr_res["rotation_applied"],
                            "transcription": ocr_res["transcription"],
                            "blocks": ocr_res["blocks"],
                            "tables": [],
                            "flagged_regions": ocr_res["flagged_regions"],
                            "render_relpath": render_rel,
                        }
                    )
            if plumber_doc:
                plumber_doc.close()
        finally:
            pdf_doc.close()
    else:
        try:
            pil_img = Image.open(str(file_path))
            pil_img.load()
        except Exception as exc:
            raise ExtractionError(f"Unreadable image file: {exc}", stage="failed_extraction")
        ocr_res = _ocr_pil_image(pil_img, 1, doc_id)
        render_rel = f"doc_{doc_id}_p1.png"
        ocr_res["oriented_rgb"].save(str(renders_dir / render_rel))
        pages_out.append(
            {
                "page_number": 1,
                "extraction_method": "ocr",
                "width": ocr_res["width"],
                "height": ocr_res["height"],
                "rotation_applied": ocr_res["rotation_applied"],
                "transcription": ocr_res["transcription"],
                "blocks": ocr_res["blocks"],
                "tables": [],
                "flagged_regions": ocr_res["flagged_regions"],
                "render_relpath": render_rel,
            }
        )

    doc_type, structured, warnings = _parse_invoice_and_entities(doc_id, file_path.name, pages_out)
    return {
        "page_count": len(pages_out),
        "document_type": doc_type,
        "pages": pages_out,
        "structured": structured,
        "warnings": warnings,
    }
