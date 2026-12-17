"""Analysis nodes for the document analysis workflow."""

import json
import logging
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from ollama import ResponseError
from pydantic import ValidationError

from workflows.state import DocumentAnalysisState

EXPORT_DIRECTORY = Path(__file__).resolve().parent.parent / "data" / "document_exports"


def _analyze_spreadsheet(state: DocumentAnalysisState) -> dict[str, Any]:
    from docs_analysis.excel_analysis import build_excel_analysis

    return {
        "analysis": build_excel_analysis(
            bytes(state["content"]), state.get("locale", "zh-CN"),
        ),
    }


def _analyze_text(state: DocumentAnalysisState) -> dict[str, Any]:
    from docs_analysis.pdf_analysis import analyze_shipping_document_text

    return {
        "analysis": analyze_shipping_document_text(
            state.get("text", ""), state.get("pages"),
        ),
    }


def _recognize_document(state: DocumentAnalysisState) -> dict[str, Any]:
    from docs_analysis.image_analysis import extract_document_ocr_data
    from docs_analysis.pdf_analysis import extract_pdf_ocr_document

    extension = Path(state["filename"]).suffix.lower()
    if extension == ".pdf":
        document = extract_pdf_ocr_document(state["content"], state.get("locale", "zh-CN"))
    else:
        document = extract_document_ocr_data(state["content"], extension)
        if not document["text"].strip():
            raise RuntimeError("OCR returned no text")
        document["ocr_pages"] = document["pages"]
    return {"document": document, "task_id": state.get("task_id") or uuid4().hex}


def _extract_document(state: DocumentAnalysisState) -> dict[str, Any]:
    from docs_analysis import image_analysis, pdf_analysis
    from docs_analysis.vision_analysis import review_missing_fields

    document = state["document"]
    pages = document["pages"]
    filename = state["filename"]
    extension = Path(filename).suffix.lower()
    analysis = pdf_analysis.analyze_shipping_document_text(document["text"], pages)
    if state.get("expected_category") == "certificate_of_origin" and analysis["category"] != "certificate_of_origin":
        analysis.update({
            "category": "certificate_of_origin",
            "category_label": "certificate_of_origin",
            "fields": {},
            "waybill": None,
            "matched": True,
        })
    if analysis["category"] == "bill_of_lading":
        from docs_analysis.bill_of_lading_ocr import enrich_bill_of_lading
        analysis = enrich_bill_of_lading(analysis, document["ocr_pages"])
    elif analysis["category"] == "certificate_of_origin":
        analysis = pdf_analysis.enrich_origin_certificate(
            analysis, image_analysis.extract_coo_document(state["content"], extension),
        )
    elif analysis["category"] == "phytosanitary_certificate":
        from docs_analysis.phytosanitary_ocr import enrich_phytosanitary_certificate
        analysis = enrich_phytosanitary_certificate(
            analysis,
            image_analysis.extract_phytosanitary_document(state["content"], extension),
        )
    analysis = review_missing_fields(analysis, pages)
    if extension == ".pdf":
        analysis.update({
            "source": "pdf",
            "page_count": document["page_count"],
            "text_source": document["text_source"],
        })
    else:
        analysis.update({
            "source": "image",
            "status": "recognized" if analysis["matched"] else "unrecognized",
        })
    return {"analysis": analysis, "document": document}


def _validate_document(state: DocumentAnalysisState) -> dict[str, Any]:
    from docs_analysis.llm.ollama_client import analyze_document_with_qwen
    from docs_analysis.vision_analysis import FIELD_VALIDATORS, REQUIRED_FIELDS

    analysis = dict(state["analysis"])
    fields = analysis.get("fields") or {}
    category = analysis.get("category")
    issues = []
    required = REQUIRED_FIELDS.get(category)
    if required is None:
        issues.append({"type": "unsupported_category", "field": None})
    else:
        for field in sorted(required):
            if not fields.get(field):
                issues.append({"type": "missing", "field": field})
    for field, validator in FIELD_VALIDATORS.items():
        value = fields.get(field)
        if value and not validator.fullmatch(str(value).strip()):
            issues.append({"type": "invalid_format", "field": field})
    for parser in ("coo_parser", "obl_parser", "phyto_parser"):
        for field in analysis.get(parser, {}).get("conflicting_fields", []):
            issues.append({"type": "conflict", "field": field, "source": parser})
    weights = []
    units = []
    for field in ("BL_NET_WEIGHT", "GROSS_WEIGHT"):
        raw = str(fields.get(field) or "")
        match = re.fullmatch(r"\s*([\d,]+(?:\.\d+)?)\s*(KG|KGS|MT|TONS?)?\s*", raw, re.IGNORECASE)
        try:
            weights.append(Decimal(match.group(1).replace(",", "")) if match else None)
        except InvalidOperation:
            weights.append(None)
        unit = match.group(2).upper() if match and match.group(2) else ""
        units.append("KG" if unit in ("KG", "KGS") else "MT" if unit else "")
    if units[0] and units[1] and units[0] != units[1]:
        issues.append({"type": "conflict", "field": "WEIGHT_UNIT", "detail": "weight units differ"})
    elif (
        None not in weights
        and (units[0] == units[1] or fields.get("WEIGHT_UNIT"))
        and weights[0] > weights[1]
    ):
        issues.append({"type": "conflict", "field": "BL_NET_WEIGHT", "detail": "net weight exceeds gross weight"})
    try:
        qwen = analyze_document_with_qwen(state["document"]["text"], pages=state["document"]["pages"])
    except (httpx.RequestError, ResponseError, ValidationError, ValueError, OSError) as error:
        logging.warning("Qwen document validation failed: %s", error)
        qwen_status = "failed"
        issues.append({"type": "qwen_error", "field": None, "detail": str(error)})
    else:
        analysis["qwen"] = qwen
        qwen_status = "complete"
        if qwen.get("document_type") == "unknown":
            issues.append({"type": "unrecognized", "field": "category", "source": "qwen"})
        if qwen.get("document_type") not in (None, "unknown", category):
            issues.append({"type": "conflict", "field": "category", "source": "qwen"})
        for field, value in qwen.get("fields", {}).items():
            if fields.get(field) and str(fields[field]).strip().casefold() != str(value).strip().casefold():
                issues.append({"type": "conflict", "field": field, "source": "qwen"})
        for field in qwen.get("evidence_status", {}).get("fields_without_evidence", []):
            issues.append({"type": "missing_evidence", "field": field, "source": "qwen"})
    validation = {
        "status": "needs_review" if issues else "valid",
        "issues": issues,
        "qwen_status": qwen_status,
    }
    analysis["validation"] = validation
    return {"analysis": analysis, "validation": validation}


def _export_document(state: DocumentAnalysisState) -> dict[str, Any]:
    from openpyxl import Workbook

    task_id = state["task_id"]
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise ValueError("Invalid task ID")
    directory = EXPORT_DIRECTORY / task_id
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "analysis.json"
    excel_path = directory / "analysis.xlsx"
    exports = {"json": str(json_path), "excel": str(excel_path)}
    analysis = {**state["analysis"], "exports": exports}
    json_path.write_text(json.dumps(analysis, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Fields"
    sheet.append(["Field", "Value"])
    def safe_cell(value):
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value) if value is not None else "")
        return "'" + text if text.startswith(("=", "+", "-", "@")) else text

    for field, value in sorted((state["analysis"].get("fields") or {}).items()):
        sheet.append([safe_cell(field), safe_cell(value)])
    metadata = workbook.create_sheet("Document")
    metadata.append(["Property", "Value"])
    for key in ("category", "source", "page_count", "text_source"):
        if key in analysis:
            metadata.append([key, safe_cell(analysis[key])])
    metadata.append(["validation_status", safe_cell(state["validation"]["status"])])
    metadata.append(["qwen_status", safe_cell(state["validation"]["qwen_status"])])
    review = workbook.create_sheet("Validation")
    review.append(["Type", "Field", "Source", "Details"])
    for issue in state["validation"]["issues"]:
        review.append([safe_cell(issue.get(key)) for key in ("type", "field", "source", "detail")])
    workbook.save(excel_path)
    return {"analysis": analysis, "exports": exports}