import re
from datetime import datetime
from docs_analysis.package_extraction import extract_package_pairs
from .document import TEMPLATES, GOODS_COLUMNS
from .boundary_detector import rectify_document
from .parser import crop_region, preprocess

def _join(items):
    return "\n".join(x["text"] for x in items if x.get("text"))

def _find(pattern, text, flags=re.I):
    values = {
        match.group(1).strip(" \t:;,.")
        for match in re.finditer(pattern, text, flags)
        if match.group(1).strip(" \t:;,.")
    }
    return next(iter(values)) if len(values) == 1 else None

def _clean_lines(text):
    return [re.sub(r"\s+", " ", x).strip() for x in text.splitlines() if x.strip()]

def _region_ocr(image, regions, engine, debug_dir=None):
    from pathlib import Path
    output = {}
    for name, box in regions.items():
        crop = crop_region(image, box)
        if crop.size == 0:
            output[name] = []
            continue
        if debug_dir:
            Path(debug_dir).mkdir(parents=True, exist_ok=True)
            import cv2
            cv2.imwrite(str(Path(debug_dir) / f"{name}.png"), crop)
        output[name] = engine.recognize(preprocess(crop))
    return output

def _column_text(table_image, column_box, engine):
    crop = crop_region(table_image, column_box)
    if crop.size == 0:
        return []
    return engine.recognize(preprocess(crop))

def parse_sudan_coo(image, engine, template_name="sudan_coo_v2", debug_dir=None):
    regions = TEMPLATES[template_name]
    if template_name == "sudan_coo_v2":
        image, _ = rectify_document(image)
    region_items = _region_ocr(image, regions, engine, debug_dir)

    text = {name: _join(items) for name, items in region_items.items()}
    header = text.get("certificate_header", "")
    exporter = text.get("exporter", "")
    producer = text.get("producer", "")
    consignee = text.get("consignee", "")
    transport = text.get("transport", "")
    goods_raw = text.get("goods_table", "")
    certification = text.get("certification", "")
    declaration = text.get("exporter_declaration", "")
    verification = text.get("customs_verification", "")

    # Re-read goods columns separately to avoid mixing adjacent cells.
    table_img = crop_region(image, regions["goods_table"])
    goods_cells = {}
    for field, box in GOODS_COLUMNS.items():
        goods_cells[field] = _join(_column_text(table_img, box, engine))

    package_pairs = extract_package_pairs(goods_cells.get("description", ""))
    package_number, package_unit = next(iter(package_pairs)) if len(package_pairs) == 1 else (None, None)

    # Extract conservatively. Keep original strings where formats are ambiguous.
    certificate_no = _find(r"Certificate[ \t]*No\.?[ \t]*[:：]?[ \t]*([A-Z0-9][A-Z0-9/_.-]{2,})", header)
    country = _find(r"Issued\s+in\s+([A-Z ]+)", header) or _find(r"\b(SUDAN)\b", header)

    bl_no = _find(r"B[ \t]*/?[ \t]*L[ \t]*NO\.?[ \t]*[:：]?[ \t]*([A-Z0-9][A-Z0-9/_.-]{2,})", transport)
    departure_date = _find(r"Departure[ \t]+Date[ \t]*[:：]?[ \t]*([0-9./-]+)", transport)
    vessel = _find(r"Vessel[ \t]+Name[ \t]*/?[ \t]*Voy\.?[ \t]*No\.?[ \t]*[:：]?[ \t]*([^\r\n]+)", transport)
    pol = _find(r"Port[ \t]+of[ \t]+loading[ \t]*[:：]?[ \t]*([^\r\n]+)", transport)
    pod = _find(r"Port[ \t]+of[ \t]+discharge[ \t]*[:：]?[ \t]*([^\r\n]+)", transport)

    hs_code = goods_cells.get("hs_code")
    hs_match = re.search(r"\b\d{6,12}\b", hs_code or goods_raw)
    hs_code_value = hs_match.group(0) if hs_match else None

    item_no = _find(r"\b(\d{1,3})\b", goods_cells.get("item_no", ""))
    origin_criterion = _find(r"\b(WO|PE|PSR|CTH|RVC)\b", goods_cells.get("origin_criterion", ""))

    weight_text = goods_cells.get("weight_quantity", "")
    gross = _find(r"GWT\s*[:：]?\s*([\d,]+(?:\.\d+)?)\s*KGS?", weight_text)
    net = _find(r"NET\s*[:：]?\s*([\d,]+(?:\.\d+)?)\s*KGS?", weight_text)

    invoice_text = goods_cells.get("invoice", "")
    invoice_no = _find(r"(?:INV(?:OICE)?\.?\s*[:：]?\s*)?([A-Z]{2,}[A-Z0-9/-]*\d[A-Z0-9/-]*)", invoice_text)
    invoice_date = _find(r"DATE\s*[:：]?\s*([0-9./-]+)", invoice_text)

    # If separate-column OCR misses a field, use a label-aware fallback from full table OCR.
    if not gross:
        gross = _find(r"GWT\s*[:：]?\s*([\d,]+(?:\.\d+)?)\s*KGS?", goods_raw)
    if not net:
        net = _find(r"NET\s*[:：]?\s*([\d,]+(?:\.\d+)?)\s*KGS?", goods_raw)
    if not invoice_no:
        invoice_no = _find(r"\b([A-Z]{2,}/\d{4,})\b", goods_raw)
    if not invoice_date:
        invoice_date = _find(r"DATE\s*[:：]?\s*([0-9./-]+)", goods_raw)

    all_items = [item for items in region_items.values() for item in items]
    confidences = [x["confidence"] for x in all_items if isinstance(x.get("confidence"), (int, float))]
    avg_conf = round(sum(confidences)/len(confidences), 4) if confidences else None

    result = {
        "document_type": "CERTIFICATE_OF_ORIGIN",
        "template": template_name,
        "certificate": {
            "certificate_no": certificate_no,
            "country": country,
        },
        "exporter": {"raw_text": exporter},
        "producer": {"raw_text": producer},
        "consignee": {"raw_text": consignee},
        "transport": {
            "raw_text": transport,
            "method": "BY SEA" if re.search(r"\bBY\s+SEA\b", transport, re.I) else None,
            "bl_no": bl_no,
            "departure_date_raw": departure_date,
            "vessel": vessel,
            "port_of_loading": pol,
            "port_of_discharge": pod,
        },
        "remarks": {"raw_text": text.get("remarks", "")},
        "goods": [{
            "item_no": item_no,
            "marks_raw": goods_cells.get("marks"),
            "description_raw": goods_cells.get("description"),
            "package_number": package_number,
            "package_unit": package_unit,
            "hs_code_raw": hs_code_value or goods_cells.get("hs_code"),
            "origin_criterion": origin_criterion,
            "gross_weight_raw": gross,
            "net_weight_raw": net,
            "invoice_no": invoice_no,
            "invoice_date_raw": invoice_date,
            "columns_raw": goods_cells,
            "table_raw": goods_raw,
        }],
        "declaration": {"raw_text": declaration},
        "certification": {"raw_text": certification},
        "verification": {"raw_text": verification},
        "quality": {
            "average_ocr_confidence": avg_conf,
            "review_required": True,
            "review_reasons": [
                "Verify names, addresses, dates, HS code, weights and invoice details against the source image.",
                "Verify stamps, signatures and handwritten marks manually.",
                "Template crop coordinates may need calibration for other scans."
            ]
        },
        "raw_ocr_by_region": text,
        "ocr_items_by_region": region_items,
    }
    return result
