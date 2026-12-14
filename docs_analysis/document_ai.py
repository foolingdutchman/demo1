"""Layout-aware, local Document AI analysis shared by PDF, image and Excel inputs."""

from collections import defaultdict
import math
import re


DOCUMENT_KEYWORDS = {
    "fumigation_certificate": (
        "fumigation certificate", "certificate of fumigation",
        "fumigation treatment certificate", "熏蒸证", "熏蒸证明",
    ),
    "certificate_of_origin": (
        "certificate of origin", "origin certificate", "export certificate",
        "certificate no", "原产地证", "产地证",
    ),
    "phytosanitary_certificate": (
        "phytosanitary certificate", "plant quarantine certificate",
        "plant quarantine form", "plant quarantine", "植检证", "植物检疫证书",
    ),
    "bill_of_lading": (
        "bill of lading", "ocean bill", "海运提单", "提单",
    ),
    "commercial_invoice": (
        "commercial invoice", "sales invoice", "税务发票", "商业发票", "发票",
    ),
    "packing_list": (
        "packing list", "packing specification", "装箱单", "箱单",
    ),
    "warehouse_manifest": (
        "warehouse manifest", "weighing list", "码单", "计重单", "称重单",
    ),
    "warehouse_warrant": (
        "warehouse warrant", "warehouse receipt warrant", "仓单",
    ),
    "warehouse_receipt": (
        "warehouse receipt", "inbound receipt", "goods received note",
        "入库单", "收货单",
    ),
    "bank_payment": (
        "bank payment", "payment advice", "payment voucher", "remittance advice",
        "银行付款单", "付款凭证", "汇款回单",
    ),
    "payment_receipt": (
        "receipt for payment", "payment receipt", "collection receipt",
        "bank receipt", "收款单", "收款凭证",
    ),
}

CATEGORY_HEADING_PRIORITY = (
    ("phytosanitary_certificate", r"phytosanitary[ \t]+certificate|plant[ \t]+quarantine(?:[ \t]+(?:form|certificate))?|植物检疫证书|植检证"),
    ("certificate_of_origin", r"certificate[ \t]+of[ \t]+origin|origin[ \t]+certificate|export[ \t]+certificate|原产地证|产地证"),
    ("bill_of_lading", r"(?:ocean[ \t]+)?bill[ \t]+of[ \t]+lading"),
    ("fumigation_certificate", r"fumigation[ \t]+certificate|certificate[ \t]+of[ \t]+fumigation|熏蒸证|熏蒸证明"),
    ("commercial_invoice", r"(?:commercial[ \t]+)?invoice|商业发票"),
    ("packing_list", r"packing[ \t]+list|装箱单|箱单"),
    ("warehouse_manifest", r"warehouse[ \t]+manifest|码单|计重单|称重单"),
    ("warehouse_warrant", r"warehouse[ \t]+warrant|仓单"),
    ("warehouse_receipt", r"warehouse[ \t]+receipt|inbound[ \t]+receipt|入库单|收货单"),
    ("bank_payment", r"(?:bank[ \t]+)?payment[ \t]+(?:advice|voucher)|银行付款单|付款凭证|汇款回单"),
    ("payment_receipt", r"(?:payment|collection)[ \t]+receipt|收款单|收款凭证"),
)

FIELD_PATTERNS = {
    "invoice_number": (
        r"(?:INVOICE|INV)[ \t]*(?:(?:NO\.?|NUMBER|#)[ \t]*[:：]?|[:：])[ \t]*"
        r"([A-Z0-9][A-Z0-9/_.-]{1,39})"
    ),
    "invoice_date": (
        r"(?:INVOICE|INV)[ \t]+DATE[ \t]*[:：]?[ \t]*"
        r"(\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4})"
    ),
    "packing_list_number": (
        r"(?:PACKING[ \t]+LIST|P/L)[ \t]*(?:(?:NO\.?|NUMBER|#)[ \t]*[:：]?|[:：])[ \t]*"
        r"([A-Z0-9][A-Z0-9/_.-]{1,39})"
    ),
    "reference_number": (
        r"(?:REFERENCE|REF\.?)[ \t]*(?:NO\.?|NUMBER)?[ \t]*[:：]?[ \t]*"
        r"([A-Z0-9][A-Z0-9/_.-]{2,39})"
    ),
    "BL_NUMBER": (
        r"(?:(?:B/?L|BL)[ \t]*\.?[ \t]*(?:NO\.?|NUMBER)[ \t]*|"
        r"BILL[ \t]+OF[ \t]+LADING[ \t]+(?:NO\.?|NUMBER)[ \t]*)"
        r"[:：]?[ \t]*([A-Z0-9][A-Z0-9/_.-]{2,})"
    ),
    "payment_date": (
        r"(?:PAYMENT|VALUE|TRANSACTION)[ \t]+DATE[ \t]*[:：]?[ \t]*"
        r"(\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4})"
    ),
    "receipt_number": (
        r"(?:RECEIPT|收款凭证|付款凭证)[ \t]*(?:NO\.?|NUMBER|号)?[ \t]*[:：]?[ \t]*"
        r"([A-Z0-9][A-Z0-9/_.-]{1,39})"
    ),
    "payer": r"(?:PAYER|汇款人|付款人)[ \t]*[:：][ \t]*([^\r\n]{2,100})",
    "payee": r"(?:PAYEE|BENEFICIARY|收款人)[ \t]*[:：][ \t]*([^\r\n]{2,100})",
    "currency": (
        r"(?<![A-Z])(USD|CNY|RMB|EUR|GBP|JPY|HKD|AUD|CAD)(?![A-Z])"
    ),
    "amount": (
        r"(?:TOTAL[ \t]+AMOUNT|AMOUNT[ \t]+PAID|付款金额|收款金额)"
        r"[ \t]*[:：]?[ \t]*(\d[\d,]*(?:\.\d+)?)"
    ),
}


def _as_bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        bbox = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    return bbox if all(math.isfinite(item) for item in bbox) else None


def normalize_items(items):
    result = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        bbox = _as_bbox(item.get("bbox"))
        if not text:
            continue
        result.append({
            "text": text,
            "bbox": bbox,
            "confidence": max(0.0, min(1.0, float(item.get("confidence") or 0))),
            "reading_order": index,
            "source": item.get("source") or "ocr",
        })
    ordered = sorted(result, key=lambda item: (
        item["bbox"][1] if item["bbox"] else float("inf"),
        item["bbox"][0] if item["bbox"] else float("inf"),
        item["reading_order"],
    ))
    for reading_order, item in enumerate(ordered):
        item["reading_order"] = reading_order
    return ordered


def _group_lines(items):
    lines = []
    for item in normalize_items(items):
        box = item["bbox"]
        if box is None:
            lines.append({"items": [item], "text": item["text"]})
            continue
        center_y = (box[1] + box[3]) / 2
        height = max(1.0, box[3] - box[1])
        line = next((
            candidate for candidate in reversed(lines)
            if candidate.get("center_y") is not None
            and abs(candidate["center_y"] - center_y) <= max(height, candidate["height"]) * 0.6
        ), None)
        if line is None:
            line = {"items": [], "center_y": center_y, "height": height}
            lines.append(line)
        line["items"].append(item)
        line["center_y"] = sum(
            ((entry["bbox"][1] + entry["bbox"][3]) / 2 for entry in line["items"]),
            0.0,
        ) / len(line["items"])
        line["height"] = max(line["height"], height)
    for line in lines:
        line["items"].sort(key=lambda item: (
            item["bbox"][0] if item["bbox"] else item["reading_order"]
        ))
        line["text"] = " ".join(entry["text"] for entry in line["items"])
        line.pop("center_y", None)
        line.pop("height", None)
    return lines


def _line_bbox(line):
    boxes = [item["bbox"] for item in line["items"] if item["bbox"]]
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes), min(box[1] for box in boxes),
        max(box[2] for box in boxes), max(box[3] for box in boxes),
    ]


def _table_candidates(lines):
    if len(lines) < 2:
        return []
    candidates = []
    current = []
    previous_centers = []
    for line in lines:
        items = [item for item in line["items"] if item["bbox"]]
        centers = [round((item["bbox"][0] + item["bbox"][2]) / 2, -1) for item in items]
        if len(items) >= 2 and (not current or previous_centers == [] or (
            len(set(centers) & set(previous_centers)) >= min(2, len(centers), len(previous_centers))
        )):
            current.append(line)
            previous_centers = centers
        else:
            if len(current) >= 2:
                candidates.append(current)
            current = [line] if len(items) >= 2 else []
            previous_centers = centers if current else []
    if len(current) >= 2:
        candidates.append(current)
    tables = []
    for rows in candidates:
        table_rows = []
        for row in rows:
            table_rows.append({
                "text": row["text"],
                "cells": [
                    {"text": item["text"], "bbox": item["bbox"], "confidence": item["confidence"]}
                    for item in row["items"]
                ],
                "bbox": _line_bbox(row),
            })
        tables.append({"rows": table_rows, "bbox": _line_bbox({"items": [
            item for row in rows for item in row["items"]
        ]})})
    return tables


def analyze_layout(pages):
    output = []
    for page_index, page in enumerate(pages or [], 1):
        items = normalize_items(page.get("items"))
        lines = _group_lines(items)
        structure_blocks = page.get("blocks")
        if isinstance(structure_blocks, list) and structure_blocks:
            blocks = []
            for index, block in enumerate(structure_blocks):
                text = str(block.get("text") or "").strip()
                if not text:
                    continue
                raw_role = str(block.get("role") or "text")
                role = (
                    "title" if "title" in raw_role or raw_role in {"header", "doc_title"}
                    else "table" if "table" in raw_role
                    else raw_role
                )
                blocks.append({
                    "role": role,
                    "text": text,
                    "bbox": _as_bbox(block.get("bbox")),
                    "reading_order": int(block.get("reading_order", index) or 0),
                    "confidence": max(0.0, min(1.0, float(block.get("confidence") or 0))),
                })
            blocks.sort(key=lambda block: (block["reading_order"], block["bbox"][1] if block["bbox"] else 0))
        else:
            blocks = []
            for line in lines:
                bbox = _line_bbox(line)
                stripped = line["text"].strip()
                role = "paragraph"
                if len(stripped) <= 100 and (
                    re.search(r"(?i)certificate|invoice|packing[ \t]+list|bill[ \t]+of[ \t]+lading|码单|入库单|收款单|付款单", stripped)
                    or (stripped.upper() == stripped and any(character.isalpha() for character in stripped))
                ):
                    role = "title"
                blocks.append({
                    "role": role, "text": stripped, "bbox": bbox,
                    "reading_order": len(blocks),
                    "confidence": min(item["confidence"] for item in line["items"])
                    if line["items"] else 0.0,
                })
        structure_tables = page.get("tables")
        tables = structure_tables if isinstance(structure_tables, list) and structure_tables else _table_candidates(lines)
        output.append({
            "page": page.get("page") or page_index,
            "width": page.get("width"),
            "height": page.get("height"),
            "blocks": blocks,
            "tables": tables,
            "visual_regions": page.get("visual_regions") or [],
            "layout_provider": page.get("layout_provider") or "heuristic",
            "layout_error": page.get("layout_error"),
            "items": items,
        })
    return output


def classify_document(text, layout=None):
    lowered = re.sub(r"\s+", " ", text or "").lower()
    scores = {category: 0 for category in DOCUMENT_KEYWORDS}
    evidence = defaultdict(list)
    heading_text = ""
    for page in layout or []:
        heading_lines = [
            block["text"] for block in page.get("blocks", [])
            if block.get("role") == "title"
        ]
        if heading_lines:
            heading_text = "\n".join(heading_lines)
            break
    heading_text = heading_text or "\n".join((text or "").splitlines()[:25])
    for line in heading_text.splitlines():
        for pattern_category, pattern in CATEGORY_HEADING_PRIORITY:
            if re.search(
                r"^[ \t]*(?:" + pattern + r")(?=$|[ \t:—-])",
                line, re.IGNORECASE,
            ):
                scores[pattern_category] += 8
                evidence[pattern_category].append("heading")
                break
        else:
            continue
        break
    for category, keywords in DOCUMENT_KEYWORDS.items():
        for keyword in keywords:
            count = lowered.count(keyword.lower())
            if count:
                scores[category] += min(3, count)
                evidence[category].append(keyword)
    phyto_signals = sum(bool(re.search(pattern, lowered)) for pattern in (
        r"plant\s+quarantine",
        r"phytosanitary",
        r"plant\s+health",
        r"ministry.*agriculture",
    ))
    if phyto_signals >= 2:
        scores["phytosanitary_certificate"] += 12
        evidence["phytosanitary_certificate"].append("plant_health_combination")
        if scores["fumigation_certificate"]:
            scores["fumigation_certificate"] = max(0, scores["fumigation_certificate"] - 8)
    coo_signals = sum(bool(re.search(pattern, lowered)) for pattern in (
        r"\borigin\b",
        r"\bexport\b.{0,80}\bcertificate\b",
        r"\bcountry\b",
        r"\binvoice\b",
        r"\btransport\b",
        r"\bcertificate\s+no\b",
    ))
    if coo_signals >= 4:
        scores["certificate_of_origin"] += 12
        evidence["certificate_of_origin"].append("sudan_export_form_combination")
    if not any(scores.values()):
        return {
            "category": None, "confidence": 0.0, "template": "unknown",
            "evidence": [], "alternatives": [],
        }
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    winner, score = ranked[0]
    next_score = ranked[1][1]
    confidence = min(0.99, 0.5 + (score - next_score) / 20 + min(score, 8) / 40)
    has_table = any(page.get("tables") for page in layout or [])
    template = "certificate" if winner in {
        "certificate_of_origin", "phytosanitary_certificate"
    } else "tabular_document" if has_table else "form_document"
    return {
        "category": winner,
        "confidence": round(confidence, 3),
        "template": template,
        "evidence": evidence[winner],
        "alternatives": [
            {"category": category, "score": value}
            for category, value in ranked[1:4] if value
        ],
    }


def extract_semantic_fields(text):
    fields = {}
    evidence = {}
    for name, pattern in FIELD_PATTERNS.items():
        matches = list(re.finditer(pattern, text or "", re.IGNORECASE | re.MULTILINE))
        values = []
        for match in matches:
            value = next((group for group in match.groups() if group is not None), match.group(0))
            value = re.sub(r"\s+", " ", value).strip(" :-\t")
            if value and value not in values:
                values.append(value)
        if len(values) == 1:
            fields[name] = values[0]
            evidence[name] = {
                "value": values[0], "confidence": 0.82,
                "source": "semantic_pattern",
            }
        elif len(values) > 1:
            evidence[name] = {
                "value": None, "confidence": 0.0,
                "source": "ambiguous_candidates", "candidates": values,
            }
    return {"fields": fields, "field_evidence": evidence, "tables": []}


def analyze_document(text, pages=None, tables=None, category=None):
    normalized_pages = []
    for page in pages or []:
        if isinstance(page, dict):
            normalized_pages.append({
                "page": page.get("page"),
                "width": page.get("width"),
                "height": page.get("height"),
                "items": normalize_items(page.get("items")),
                "visual_regions": page.get("visual_regions") or [],
                "blocks": page.get("blocks") or [],
                "tables": page.get("tables") or [],
                "layout_provider": page.get("layout_provider"),
                "layout_error": page.get("layout_error"),
            })
    layout = analyze_layout(normalized_pages)
    for page in layout:
        for table in page.get("tables", []):
            table.setdefault("confidence", min(
                (cell.get("confidence", 0) for row in table.get("rows", [])
                 for cell in row.get("cells", [])), default=0.0,
            ))
    classification = classify_document(text, layout)
    if tables and classification["template"] != "certificate":
        classification["template"] = "tabular_document"
    if category is not None:
        classification.update({
            "category": category,
            "confidence": 1.0,
            "template": "tabular_document" if tables else classification["template"],
            "evidence": ["structured_input"],
        })
    semantic = extract_semantic_fields(text)
    if tables:
        semantic["tables"] = tables
    else:
        semantic["tables"] = [
            table for page in layout for table in page.get("tables", [])
        ]
    return {
        "version": 1,
        "classification": classification,
        "layout": {"pages": layout},
        "ocr": {
            "reading_order": [
                {
                    "page": page.get("page"), "text": item["text"],
                    "bbox": item["bbox"], "confidence": item["confidence"],
                    "source": item["source"], "order": item["reading_order"],
                }
                for page in layout for item in page.get("items", [])
            ],
            "average_confidence": round(sum(
                item["confidence"] for page in layout for item in page.get("items", [])
            ) / max(1, sum(len(page.get("items", [])) for page in layout)), 3),
        },
        "semantic": semantic,
    }
