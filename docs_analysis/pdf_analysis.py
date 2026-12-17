import base64
import re
from collections import Counter
from io import BytesIO

from i18n import translate
from docs_analysis.document_ai import analyze_document
from docs_analysis.package_extraction import coo_package_pairs, extract_package_pairs


PDF_EXTENSIONS = {".pdf"}
DOCUMENT_CATEGORY_LABELS = {
    None: "unrecognized",
    "bill_of_lading": "bill_of_lading",
    "certificate_of_origin": "certificate_of_origin",
    "fumigation_certificate": "fumigation_certificate",
    "phytosanitary_certificate": "phytosanitary_certificate",
    "commercial_invoice": "commercial_invoice",
    "packing_list": "packing_list",
    "warehouse_manifest": "warehouse_manifest",
    "warehouse_warrant": "warehouse_warrant",
    "warehouse_receipt": "warehouse_receipt",
    "bank_payment": "bank_payment",
    "payment_receipt": "payment_receipt",
}


class PdfAnalysisError(Exception):
    pass


def extract_pdf_text(pdf_bytes, locale="zh-CN"):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError as error:
        raise PdfAnalysisError(
            translate(locale, "pdf.missing_library")) from error

    try:
        reader = PdfReader(BytesIO(pdf_bytes))
        text = (reader.pages[0].extract_text() or "").strip() if reader.pages else ""
    except (PdfReadError, OSError, ValueError) as error:
        raise PdfAnalysisError(
            translate(locale, "pdf.read_error", error=error)) from error

    return len(reader.pages), text


_ORIGINAL_EXTRACT_PDF_TEXT = extract_pdf_text


def extract_pdf_document(pdf_bytes, locale="zh-CN"):
    if extract_pdf_text is not _ORIGINAL_EXTRACT_PDF_TEXT:
        page_count, text = extract_pdf_text(pdf_bytes, locale)
        lines = [line for line in str(text or "").splitlines() if line.strip()]
        return [{
            "page": 1, "width": None, "height": None,
            "items": [
                {"text": line, "bbox": None, "confidence": 1.0, "source": "pdf_text"}
                for line in lines
            ], "visual_regions": [],
        }] if lines else [{
            "page": 1, "width": None, "height": None,
            "items": [], "visual_regions": [],
        }] if page_count else []
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError as error:
        raise PdfAnalysisError(
            translate(locale, "pdf.missing_library")) from error
    try:
        reader = PdfReader(BytesIO(pdf_bytes))
        pages = []
        if reader.pages:
            page_number = 1
            page = reader.pages[0]
            width = float(page.mediabox.width)
            height = float(page.mediabox.height)
            items = []

            def visitor(text, cm, tm, font, font_size):
                value = str(text or "").strip()
                if not value:
                    return
                size = float(font_size or 10)
                x = float(tm[4])
                y = height - float(tm[5])
                items.append({
                    "text": value,
                    "bbox": [x, max(0.0, y - size), x + max(size, len(value) * size * .6), y],
                    "confidence": 1.0, "source": "pdf_text",
                })

            page.extract_text(visitor_text=visitor)
            pages.append({
                "page": page_number, "width": width, "height": height,
                "items": items, "visual_regions": [],
            })
        return pages
    except (PdfReadError, OSError, TypeError, ValueError) as error:
        raise PdfAnalysisError(
            translate(locale, "pdf.read_error", error=error)) from error


def _normalize_document_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _boxes_overlap(left, right):
    if not left or not right:
        return False
    return (
        min(left[2], right[2]) > max(left[0], right[0])
        and min(left[3], right[3]) > max(left[1], right[1])
    )


def _merge_document_items(primary, secondary):
    merged = list(primary or [])
    for candidate in secondary or []:
        candidate_text = _normalize_document_text(candidate.get("text")).casefold()
        candidate_box = candidate.get("bbox")
        duplicate = any(
            _normalize_document_text(existing.get("text")).casefold() == candidate_text
            and (
                existing.get("bbox") == candidate_box
                or _boxes_overlap(existing.get("bbox"), candidate_box)
            )
            for existing in merged
        )
        if not duplicate:
            merged.append(candidate)
    return merged


def _layout_document_text(page):
    blocks = sorted(
        page.get("blocks") or [],
        key=lambda block: (
            block.get("reading_order") if isinstance(block.get("reading_order"), int) else 10 ** 9,
            (block.get("bbox") or [0, 10 ** 9])[1],
            (block.get("bbox") or [0, 0])[0],
        ),
    )
    sections = []
    for block in blocks:
        role = str(block.get("role") or "").casefold()
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if role == "table":
            continue
        sections.append(text)
    tables = []
    for table in page.get("tables") or []:
        for row in table.get("rows") or []:
            line = " | ".join(
                _normalize_document_text(cell.get("text"))
                for cell in row.get("cells") or []
                if _normalize_document_text(cell.get("text"))
            )
            if line:
                tables.append(line)
    if tables:
        sections.extend(tables)
    block_text = "\n".join(sections).strip()
    item_text = "\n".join(
        item["text"] for item in page.get("items") or [] if item.get("text")
    ).strip()
    combined = "\n".join(part for part in (block_text, item_text) if part)
    seen = set()
    lines = []
    for line in combined.splitlines():
        normalized = _normalize_document_text(line)
        key = normalized.casefold()
        if normalized and key not in seen:
            seen.add(key)
            lines.append(normalized)
    return "\n".join(lines)


def build_pdf_analysis(pdf_bytes, locale="zh-CN"):
    page_count, text = extract_pdf_text(pdf_bytes, locale)
    word_count = len(re.findall(r"\b[\w'-]+\b", text))
    tokens = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", text.lower())
    frequent = Counter(token for token in tokens if len(
        token) > 1).most_common(10)
    return {
        "type": "pdf",
        "page_count": page_count,
        "character_count": len(text),
        "word_count": word_count,
        "frequent_words": [
            {"word": word, "count": count} for word, count in frequent
        ],
        "text": text,
    }


def _origin_certificate_fields(text):
    fields = {}
    combined_voyage = re.search(
        r"(?im)^[ \t]*VESSEL[ \t]+NAME[ \t]*/[ \t]*VOY(?:AGE)?\.?"
        r"[ \t]*(?:NO\.?|NUMBER)[ \t]*[:：][ \t]*([^\r\n]*)",
        text,
    )
    if combined_voyage:
        fields["VOYAGE_NUMBER"] = combined_voyage.group(1).strip()

    lines = text.splitlines()
    invoice_labels = [
        (index, match.group(1).strip())
        for index, line in enumerate(lines)
        if (match := re.fullmatch(r"[ \t]*INV[ \t]*[:：][ \t]*(.*?)[ \t]*", line, re.IGNORECASE))
    ]
    if len(invoice_labels) != 1:
        return fields
    invoice_index, invoice_inline = invoice_labels[0]
    section = []
    for line in lines[invoice_index + 1:invoice_index + 41]:
        if re.match(r"[ \t]*1[3-9][.)]", line):
            break
        section.append(line)
    date_labels = [
        (index, match.group(1).strip())
        for index, line in enumerate(section)
        if (match := re.fullmatch(r"[ \t]*DATE[ \t]*[:：][ \t]*(.*?)[ \t]*", line, re.IGNORECASE))
    ]
    if re.fullmatch(r"[A-Z0-9][A-Z0-9/_.-]*", invoice_inline, re.IGNORECASE):
        fields["COO_INOVICE_NUMBER"] = invoice_inline
    if len(date_labels) != 1:
        return fields
    date_index, date_inline = date_labels[0]
    if not invoice_inline:
        candidates = [
            line.strip() for line in section[:date_index]
            if re.fullmatch(
                r"(?=[A-Z0-9/_.-]*[A-Z])(?=[A-Z0-9/_.-]*\d)"
                r"[A-Z0-9]+(?:[/_.-][A-Z0-9]+)+",
                line.strip(), re.IGNORECASE,
            )
        ]
        if len(candidates) == 1:
            fields["COO_INOVICE_NUMBER"] = candidates[0]
    if "COO_INOVICE_NUMBER" in fields:
        dates = [
            value.strip() for value in [date_inline, *section[date_index + 1:date_index + 13]]
            if re.fullmatch(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4}", value.strip())
        ]
        if len(set(dates)) == 1:
            fields["COO_INVOICE_DATE"] = dates[0]
    return fields


def _suggest_waybill_number(text):
    lines = text.splitlines()
    label = re.compile(
        r"(?i)(?:\bbill[ \t]+of[ \t]+lading[ \t]+(?:no\.?|number)"
        r"|\bb[ \t]*/[ \t]*l[ \t]*(?:no\.?|number))[ \t]*[:：]?[ \t]*$"
    )
    boundary = re.compile(
        r"(?i)^[ \t]*(?:shipper|consignee|notify|booking|reference|vessel|"
        r"port[ \t]+of[ \t]+(?:loading|discharge))[ \t]*(?:$|[:：]|\b)"
    )
    candidates = {}
    for index, line in enumerate(lines[:60]):
        if not label.search(line):
            continue
        for following in lines[index + 1:index + 6]:
            value = following.strip().lstrip(":：").strip()
            if boundary.match(value):
                break
            compact = re.sub(r"[ \t]+", "", value)
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_.-]{5,31}", compact)
                    or not re.search(r"[A-Za-z]", compact)
                    or not re.search(r"\d", compact)):
                continue
            if value != compact and not re.fullmatch(r"[A-Za-z]{2,8}[ \t]+\d{5,}", value):
                continue
            candidates.setdefault(compact.upper(), value)
    return next(iter(candidates.values())) if len(candidates) == 1 else None


# Require a label separator so address text such as BLOCK58 cannot supply a bill number.
_INLINE_BL_NUMBER = re.compile(
    r"\b(?:BIL{1,2}\s*OF\s*LADING|BIL{1,2}|B\s*/?\s*L)"
    r"(?:\s*\.?\s*(?:NUMBER|NO\.?)\s*[:：]?\s*|\s*[:：]\s*|\s+)"
    r"([A-Z0-9][A-Z0-9/_.-]{3,34})(?![A-Z0-9/_.-])",
    re.IGNORECASE,
)


def _table_field_candidates(pages):
    candidates = {}
    if not pages:
        return candidates
    label_patterns = {
        "BL_NUMBER": re.compile(
            r"(?:\bB\s*/\s*L\b|\bBL\b|BILL\s*(?:OF)?\s*LADING\s*(?:NO\.?|NUMBER)?|提单号)",
            re.IGNORECASE,
        ),
        "BL_NET_WEIGHT": re.compile(r"\bNET\s*(?:WEIGHT|WT\.?)\b|净重", re.IGNORECASE),
        "GROSS_WEIGHT": re.compile(r"\bGROSS\s*(?:WEIGHT|WT\.?)\b|毛重", re.IGNORECASE),
        "WEIGHT_UNIT": re.compile(r"\bWEIGHT\s*UNIT\b|重量单位", re.IGNORECASE),
        "PACK_NUMBER": re.compile(r"(?:NO\.?\s+OF\s+)?PACKAGES?|BALES?|BAGS?", re.IGNORECASE),
        "port_of_loading": re.compile(r"PORT\s+OF\s+LOADING", re.IGNORECASE),
        "port_of_discharge": re.compile(r"PORT\s+OF\s+DISCHARGE", re.IGNORECASE),
        "vessel": re.compile(r"\bVESSEL\b|船名", re.IGNORECASE),
        "consignee": re.compile(r"\bCONSIGNEE\b|收货人", re.IGNORECASE),
    }
    validators = {
        "BL_NUMBER": lambda value: bool(re.fullmatch(
            r"(?=[A-Z0-9/_.-]{4,35}$)(?=.*[A-Z])(?=.*\d)[A-Z0-9/_.-]+",
            value.upper(),
        )) and not re.search(r"(?:BILL|LADING|NUMBER|BOOKING|REFERENCE)", value, re.IGNORECASE),
        "BL_NET_WEIGHT": lambda value: bool(re.search(r"\d[\d,.]*(?:\s*(?:KG|KGS|MT|TONS?))?\b", value, re.IGNORECASE)),
        "GROSS_WEIGHT": lambda value: bool(re.search(r"\d[\d,.]*(?:\s*(?:KG|KGS|MT|TONS?))?\b", value, re.IGNORECASE)),
        "WEIGHT_UNIT": lambda value: bool(re.fullmatch(r"\s*(?:KG|KGS|MT|TONS?)\s*", value, re.IGNORECASE)),
        "PACK_NUMBER": lambda value: bool(re.fullmatch(r"\d[\d,]*(?:\.\d+)?", value)),
        "port_of_loading": lambda value: bool(re.fullmatch(
            r"[A-Z][A-Z ]{2,40}", re.sub(r"\s+", " ", value.upper()),
        )) and not re.search(r"\d|PORT\s+OF\s+LOADING", value, re.IGNORECASE),
        "port_of_discharge": lambda value: bool(re.fullmatch(
            r"[A-Z][A-Z ]{2,40}", re.sub(r"\s+", " ", value.upper()),
        )) and not re.search(r"\d|PORT\s+OF\s+DISCHARGE", value, re.IGNORECASE),
        "vessel": lambda value: bool(re.fullmatch(
            r"[A-Z][A-Z0-9 /-]{2,40}", re.sub(r"\s+", " ", value.upper()),
        )) and (" " in value.strip() or value.upper().isalpha())
        and not re.search(r"\b(?:VESSEL|VOYAGE|PORT|CONSIGNEE|SHIPPER)\b", value, re.IGNORECASE),
        "consignee": lambda value: bool(re.fullmatch(
            r"[A-Z][A-Z0-9 ,.&/-]{3,80}", re.sub(r"\s+", " ", value.upper()),
        )) and not re.search(
            r"\b(?:SHIPPER|CONSIGNEE|NOTIFY|PORT|VESSEL|VOYAGE|NUMBER)\b",
            value, re.IGNORECASE,
        ),
    }

    def add(field, value):
        value = re.sub(r"\s+", " ", str(value or "")).strip(" :\t")
        if (
            not value
            or any(pattern.search(value) for key, pattern in label_patterns.items()
                   if not (field == key == "BL_NUMBER" and re.match(r"BL[-/]", value, re.I)))
            or (field in validators and not validators[field](value))
        ):
            return
        values = candidates.setdefault(field, set())
        if len(values) < 8:
            values.add(value)

    def inline_bl_number(cell):
        match = _INLINE_BL_NUMBER.search(cell)
        return match.group(1) if match and validators["BL_NUMBER"](match.group(1)) else ""

    for page in pages or []:
        for table in page.get("tables") or []:
            rows = table.get("rows") or []
            grid = [
                [str(cell.get("text") or "") for cell in row.get("cells") or []]
                for row in rows
            ]
            for row_index, row in enumerate(grid):
                for column_index, cell in enumerate(row):
                    inline_number = inline_bl_number(cell)
                    add("BL_NUMBER", inline_number)
                    for field, label_pattern in label_patterns.items():
                        if field == "BL_NUMBER" and inline_number:
                            continue
                        if not label_pattern.search(cell):
                            continue
                        nearby = []
                        for delta in (-1, 1):
                            target = column_index + delta
                            if 0 <= target < len(row):
                                nearby.append(row[target])
                        for delta in (1, -1):
                            target = row_index + delta
                            if 0 <= target < len(grid):
                                target_row = grid[target]
                                if column_index < len(target_row):
                                    nearby.append(target_row[column_index])
                        for value in nearby:
                            add(field, value)
    return {
        field: next(iter(values))
        for field, values in candidates.items()
        if len(values) == 1
    }


def _split_line_field_candidates(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    labels = {
        "BL_NUMBER": re.compile(
            r"(?:B\s*/?\s*L|BL|BIL{1,2}\s*OF\s+LADING)\s*(?:NO\.?|NUMBER)?\s*[:：]?$",
            re.IGNORECASE,
        ),
        "BL_NET_WEIGHT": re.compile(
            r"NET\s+(?:WEIGHT|WT\.?)\s*[:：]?$", re.IGNORECASE,
        ),
        "WEIGHT_UNIT": re.compile(
            r"WEIGHT\s*UNIT\s*[:：]?$", re.IGNORECASE,
        ),
        "GROSS_WEIGHT": re.compile(
            r"GROSS\s+(?:WEIGHT|WT\.?)\s*[:：]?$", re.IGNORECASE,
        ),
        "PACK_NUMBER": re.compile(
            r"(?:NO\.?\s+OF\s+)?PACKAGES?\s*[:：]?$", re.IGNORECASE,
        ),
    }
    known_labels = re.compile(
        r"(?:SHIPPER|CONSIGNEE|NOTIFY|VESSEL|VOYAGE|PORT\s+OF\s+"
        r"LOADING|PORT\s+OF\s+DISCHARGE|NET\s+WEIGHT|GROSS\s+WEIGHT|PACKAGES?|"
        r"BILL\s+OF\s+LADING|B/L|BL|PLACE\s+OF|NUMBER)\b",
        re.IGNORECASE,
    )
    validators = {
        "BL_NUMBER": lambda value: bool(re.fullmatch(
            r"(?=[A-Z0-9/_.-]{4,35}$)(?=.*[A-Z])(?=.*\d)[A-Z0-9/_.-]+",
            re.sub(r"\s+", "", value).upper(),
        )),
        "BL_NET_WEIGHT": lambda value: bool(re.fullmatch(
            r"\d[\d,.]*(?:\.\d+)?(?:\s*(?:KG|KGS|MT|TONS?))?", value, re.IGNORECASE,
        )),
        "GROSS_WEIGHT": lambda value: bool(re.fullmatch(
            r"\d[\d,.]*(?:\.\d+)?(?:\s*(?:KG|KGS|MT|TONS?))?", value, re.IGNORECASE,
        )),
        "WEIGHT_UNIT": lambda value: bool(re.fullmatch(
            r"(?:KG|KGS|MT|TONS?)", value, re.IGNORECASE,
        )),
        "PACK_NUMBER": lambda value: bool(re.fullmatch(
            r"\d[\d,]*(?:\.\d+)?", value,
        )),
    }
    result = {}
    for index, line in enumerate(lines):
        inline_match = _INLINE_BL_NUMBER.search(line)
        if (
            inline_match
            and validators["BL_NUMBER"](inline_match.group(1))
            and "BL_NUMBER" not in result
        ):
            result["BL_NUMBER"] = re.sub(r"\s+", "", inline_match.group(1))
        for field, label in labels.items():
            if field in result or not label.fullmatch(line):
                continue
            for value in lines[index + 1:index + 2]:
                if known_labels.search(value):
                    break
                candidate = value.strip(" :\t")
                if field == "BL_NUMBER" and extract_package_pairs(candidate):
                    break
                if field in {"BL_NET_WEIGHT", "GROSS_WEIGHT"}:
                    candidate = re.sub(r"[Oo]", "0", candidate)
                if validators[field](candidate):
                    result[field] = re.sub(r"\s+", " ", candidate)
                    break
    return result


def _certificate_number_from_context(text, category):
    if category not in {"phytosanitary_certificate", "certificate_of_origin"}:
        return ""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    patterns = (
        re.compile(
            r"(?:CERTIFICATE|PHYTOSANITARY|PLANT\s+QUARANTINE)"
            r"[^\n]{0,35}?\b(?:NO\.?|NUMBER)\s*[:：]?\s*"
            r"([A-Z0-9][A-Z0-9/_.-]{4,})",
            re.IGNORECASE,
        ),
        re.compile(r"\bNO\.?\s*[:：]?\s*([A-Z0-9][A-Z0-9/_.-]{4,})", re.IGNORECASE),
    )
    context_pattern = re.compile(
        r"PHYTOSANITARY|PLANT\s+QUARANTINE|CERTIFICATE\s+OF\s+ORIGIN|ORIGIN\s+CERTIFICATE",
        re.IGNORECASE,
    )
    values = set()
    for index, line in enumerate(lines):
        contextual = context_pattern.search(line) or any(
            context_pattern.search(previous) for previous in lines[max(0, index - 3):index]
        )
        if not contextual:
            continue
        for pattern in patterns:
            for match in pattern.finditer(line):
                value = match.group(1).upper()
                if len(re.sub(r"\D", "", value)) >= 4 or "/" in value:
                    values.add(value)
    return next(iter(values)) if len(values) == 1 else ""


def _weight_units_from_context(text):
    return {
        match.group(1).upper()
        for match in re.finditer(
            r"(?:NET|GROSS)\s+(?:WEIGHT|WT\.?)[^\r\n]{0,40}?\b(KGS?|MTS?|TONS?)\b",
            text or "",
            re.IGNORECASE,
        )
    }


def analyze_shipping_document_text(text, pages=None):
    document_ai = analyze_document(text or "", pages=pages)
    category = document_ai["classification"]["category"]
    fields = {}
    field_patterns = {
        "document_number": (
            r"(?:B/?L|BL|CERTIFICATE)\s*(?:NO\.?|NUMBER)\s*[:：]?\s*([A-Z0-9/_.-]+)"
        ),
        "vessel": r"VESSEL(?:\s*&\s*VOYAGE)?\s*[:：]?\s*([^\n\r]{3,80})",
        "port_of_loading": (
            r"PORT\s+OF\s+LOADING\s*[:：]?\s*([^\n\r]{2,80})"
        ),
        "port_of_discharge": (
            r"PORT\s+OF\s+DISCHARGE\s*[:：]?\s*([^\n\r]{2,80})"
        ),
        "country_of_origin": (
            r"(?:COUNTRY|PLACE)\s+OF\s+ORIGIN\s*[:：]?\s*([^\n\r]{2,80})"
        ),
        "issue_date": (
            r"(?:DATE\s+OF\s+ISSUE|ISSUED\s+ON|DATE)\s*[:：]?\s*"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{4}-\d{2}-\d{2})"
        ),
        "consignee": r"CONSIGNEE\s*[:：]?\s*([^\n\r]{2,120})",
        "BL_NUMBER": (
            r"(?:(?:B/?L|BL)[ \t]*\.?[ \t]*(?:NO\.?|NUMBER)[ \t]*|"
            r"BILL[ \t]+OF[ \t]+LADING[ \t]+(?:NO\.?|NUMBER)[ \t]*|"
            r"提单号(?:码)?[ \t]*)"
            r"[:：]?[ \t]*([A-Z0-9][A-Z0-9/_.-]{2,})"
        ),
        "certificate_number": (
            r"(?:CERTIFICATE(?:\s+OF\s+ORIGIN)?|"
            r"PHYTOSANITARY\s+CERTIFICATE|产地证|原产地证|植检证)"
            r"[ \t]*(?:NO\.?|NUMBER|号(?:码)?)[ \t]*[:：]?[ \t]*"
            r"([A-Z0-9][A-Z0-9/_.-]{2,})"
        ),
        "BL_NET_WEIGHT": (
            r"(?:NET\s+WEIGHT|NET\s+WT\.?)\s*[:：]?\s*(\d[\d,.]*)|"
            r"GROSS\s*/\s*NET(?:\s+WEIGHT)?\s*[:：]?\s*"
            r"[\d,.]+\s*/\s*([\d,.]+)"
        ),
        "GROSS_WEIGHT": (
            r"(?:GROSS\s+WEIGHT|GROSS\s+WT\.?|"
            r"GROSS\s*/\s*NET(?:\s+WEIGHT)?)"
            r"\s*[:：]?\s*(\d[\d,.]*)"
        ),
        "WEIGHT_UNIT": (
            r"(?:NET\s+WEIGHT|NET\s+WT\.?|GROSS\s+WEIGHT|GROSS\s+WT\.?|"
            r"GROSS\s*/\s*NET(?:\s+WEIGHT)?)\s*[:：]?\s*[\d,.]+"
            r"(?:\s*/\s*[\d,.]+)?\s*(KGS?|KILOS?|MTS?|TONS?)"
        ),
        "DEPARTURE_DATE": (
            r"(?:ETD|DEPARTURE\s+DATE|DATE\s+OF\s+DEPARTURE|SAILED\s+ON)"
            r"\s*[:：]?\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
            r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|[A-Z]{3,9}\s+\d{1,2},?\s+\d{4})"
        ),
        "ARRIVAL_DATE": (
            r"(?:ETA|ARRIVAL\s+DATE|DATE\s+OF\s+ARRIVAL)"
            r"\s*[:：]?\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
            r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|[A-Z]{3,9}\s+\d{1,2},?\s+\d{4})"
        ),
        "PACK_NUMBER": (
            r"(?:NO\.?\s+OF\s+PACKAGES|PACKAGES?|BAGS?|BALES?)"
            r"\s*[:：]?\s*([\d,]+)"
        ),
        "PACK_UNIT": (
            r"(?:NO\.?\s+OF\s+PACKAGES|PACKAGES?)\s*[:：]?\s*[\d,]+\s*"
            r"(BAGS?|BALES?|PACKAGES?|PALLETS?|CASES?|CARTONS?)"
        ),
        "VOYAGE_NUMBER": (
            r"(?:VOYAGE|VOY\.?|VESSEL\s+VOYAGE)\s*(?:NO\.?|NUMBER)?\s*"
            r"[:：]?\s*([A-Z0-9/-]+)"
        ),
        "COO_INOVICE_NUMBER": (
            r"(?:COO\s+INVOICE|ORIGIN\s+INVOICE|INVOICE)"
            r"\s*(?:NO\.?|NUMBER)\s*[:：]?\s*([A-Z0-9/_.-]+)"
        ),
        "COO_INVOICE_DATE": (
            r"(?:COO\s+INVOICE|ORIGIN\s+INVOICE|INVOICE)\s*DATE"
            r"\s*[:：]?\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
            r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})"
        ),
    }
    if category == "certificate_of_origin":
        field_patterns["PACK_NUMBER"] = (
            r"(?:NO\.?[ \t]+OF[ \t]+PACKAGES|PACKAGES?|BAGS?|BALES?)"
            r"[ \t]*[:：]?[ \t]*([\d,]+)(?![\d,.])"
        )
        field_patterns["PACK_UNIT"] = (
            r"(?:NO\.?[ \t]+OF[ \t]+PACKAGES|PACKAGES?)[ \t]*[:：]?[ \t]*[\d,]+[ \t]+"
            r"(BAGS?|BALES?|PACKAGES?|PALLETS?|CASES?|CARTONS?)"
        )
    for field, pattern in field_patterns.items():
        match = re.search(pattern, text or "", flags=re.IGNORECASE)
        if match:
            value = next(
                (group for group in match.groups() if group is not None),
                match.group(0),
            )
            fields[field] = re.sub(r"\s+", " ", value).strip(" :-\t")
    if category == "certificate_of_origin":
        origin_fields = _origin_certificate_fields(text or "")
        for field, value in origin_fields.items():
            if value:
                fields[field] = value
            else:
                fields.pop(field, None)
    analysis = {
        "category": category,
        "category_label": DOCUMENT_CATEGORY_LABELS.get(category, "unrecognized"),
        "fields": fields,
        "text": text or "",
        "matched": category is not None,
        "waybill": (
            {
                field: fields.get(field, "")
                for field in (
                    "BL_NUMBER",
                    "BL_NET_WEIGHT",
                    "GROSS_WEIGHT",
                    "WEIGHT_UNIT",
                    "DEPARTURE_DATE",
                    "ARRIVAL_DATE",
                    "PACK_NUMBER",
                    "PACK_UNIT",
                    "VOYAGE_NUMBER",
                    "COO_INOVICE_NUMBER",
                    "COO_INVOICE_DATE",
                )
            }
            if category == "bill_of_lading"
            else None
        ),
        "document_ai": document_ai,
    }
    analysis["fields"].update({
        key: value for key, value in document_ai["semantic"]["fields"].items()
    })
    table_fields = _table_field_candidates(pages)
    split_fields = _split_line_field_candidates(text)
    table_fields = {**split_fields, **table_fields}
    for field, value in table_fields.items():
        previous = analysis["fields"].get(field)
        replace_weak_weight = (
            field in {"BL_NET_WEIGHT", "GROSS_WEIGHT"}
            and previous is not None
            and len(re.sub(r"\D", "", str(previous))) < 4
            and len(re.sub(r"\D", "", value)) >= 4
        )
        if previous is None or replace_weak_weight:
            analysis["fields"][field] = value
        if analysis.get("waybill") is not None and field in analysis["waybill"]:
            if not analysis["waybill"].get(field) or replace_weak_weight:
                analysis["waybill"][field] = value
    if analysis["fields"].get("BL_NET_WEIGHT"):
        unit_match = re.search(
            r"\b(KG|KGS|MT|TONS?)\b",
            str(analysis["fields"]["BL_NET_WEIGHT"]), re.IGNORECASE,
        )
        if unit_match:
            analysis["fields"].setdefault("WEIGHT_UNIT", unit_match.group(1).upper())
            if analysis.get("waybill") is not None:
                analysis["waybill"].setdefault("WEIGHT_UNIT", unit_match.group(1).upper())
    if not analysis["fields"].get("certificate_number"):
        certificate_number = _certificate_number_from_context(text or "", category)
        if certificate_number:
            analysis["fields"]["certificate_number"] = certificate_number
    weight_units = _weight_units_from_context(text or "")
    if len(weight_units) == 1:
        weight_unit = next(iter(weight_units))
        analysis["fields"].setdefault("WEIGHT_UNIT", weight_unit)
        if analysis.get("waybill") is not None:
            analysis["waybill"].setdefault("WEIGHT_UNIT", weight_unit)
    elif len(weight_units) > 1:
        analysis["fields"].pop("WEIGHT_UNIT", None)
        if analysis.get("waybill") is not None:
            analysis["waybill"]["WEIGHT_UNIT"] = ""
    if category in {"bill_of_lading", "certificate_of_origin", "phytosanitary_certificate"} and not fields.get("BL_NUMBER"):
        suggested = _suggest_waybill_number(text or "")
        if suggested:
            analysis["suggested_fields"] = {"BL_NUMBER": suggested}
    return analysis


def enrich_origin_certificate(analysis, result):
    pages = result.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("Certificate parser returned no pages")
    mapping = {
        "BL_NUMBER": ("transport", "bl_no"),
        "certificate_number": ("certificate", "certificate_no"),
        "COUNTRY_OF_ORIGIN": ("certificate", "country"),
        "DEPARTURE_DATE": ("transport", "departure_date_raw"),
        "VOYAGE_NUMBER": ("transport", "voyage_number"),
        "VESSEL": ("transport", "vessel"),
        "PORT_OF_LOADING": ("transport", "port_of_loading"),
        "PORT_OF_DISCHARGE": ("transport", "port_of_discharge"),
        "COO_INOVICE_NUMBER": ("goods", "invoice_no"),
        "COO_INVOICE_DATE": ("goods", "invoice_date_raw"),
        "BL_NET_WEIGHT": ("goods", "net_weight_raw"),
        "GROSS_WEIGHT": ("goods", "gross_weight_raw"),
        "PACK_NUMBER": ("goods", "package_number"),
        "PACK_UNIT": ("goods", "package_unit"),
    }
    candidates = {name: [] for name in mapping}
    ambiguous_packages = False
    for page in pages:
        if not isinstance(page, dict) or page.get("document_type") != "CERTIFICATE_OF_ORIGIN":
            raise ValueError("Invalid certificate parser result")
        for field, (section, key) in mapping.items():
            groups = page.get(section)
            groups = groups if isinstance(groups, list) else [groups]
            for group in groups:
                if isinstance(group, dict):
                    value = group.get(key)
                    # Older parser results store the combined vessel/voyage line in vessel.
                    if field == "VOYAGE_NUMBER" and not value:
                        value = group.get("vessel")
                    if field == "VESSEL" and not group.get("voyage_number"):
                        continue
                    if isinstance(value, str) and value.strip():
                        candidates[field].append(" ".join(value.split()))
        goods_items = page.get("goods")
        goods_items = goods_items if isinstance(goods_items, list) else [goods_items]
        for goods in goods_items:
            if not isinstance(goods, dict):
                continue
            description = goods.get("description_raw")
            marks = goods.get("marks_raw")
            pairs = coo_package_pairs(
                marks if isinstance(marks, str) else "",
                description if isinstance(description, str) else "",
            )
            if len(pairs) > 1:
                ambiguous_packages = True
            elif len(pairs) == 1:
                number, unit = next(iter(pairs))
                candidates["PACK_NUMBER"].append(number)
                candidates["PACK_UNIT"].append(unit)

    fields = dict(analysis["fields"])
    conflicts = []
    for field, values in candidates.items():
        existing = fields.get(field) or fields.get(field.lower())
        values = ([existing] if existing else []) + values
        if not values:
            continue
        normalized = {str(value).upper().replace(",", "").strip() for value in values}
        if field == "PACK_UNIT":
            normalized = {value.removesuffix("S") for value in normalized}
        if len(normalized) > 1:
            fields.pop(field, None)
            fields.pop(field.lower(), None)
            conflicts.append(field)
        else:
            fields[field] = existing if existing else values[-1]
    if ambiguous_packages or any(field in conflicts for field in ("PACK_NUMBER", "PACK_UNIT")):
        for field in ("PACK_NUMBER", "PACK_UNIT"):
            fields.pop(field, None)
            fields.pop(field.lower(), None)
            conflicts.append(field)
    if any(fields.get(field) for field in ("BL_NET_WEIGHT", "GROSS_WEIGHT")):
        if fields.get("WEIGHT_UNIT") and fields["WEIGHT_UNIT"].upper() not in ("KG", "KGS"):
            for field in ("BL_NET_WEIGHT", "GROSS_WEIGHT"):
                if candidates[field]:
                    fields.pop(field, None)
                    conflicts.append(field)
        elif any(candidates[field] for field in ("BL_NET_WEIGHT", "GROSS_WEIGHT")):
            fields["WEIGHT_UNIT"] = "KGS"
    analysis["fields"] = fields
    analysis["coo_parser"] = {"pages": pages, "conflicting_fields": sorted(set(conflicts))}
    return analysis


def extract_pdf_ocr_document(pdf_bytes, locale="zh-CN"):
    total_page_count, _ = extract_pdf_text(pdf_bytes, locale)
    pages = extract_pdf_document(pdf_bytes, locale)
    native_texts = [
        "\n".join(item["text"] for item in page.get("items", []))
        for page in pages
    ]
    ocr_text = ""
    ocr_pages = []
    from docs_analysis.image_analysis import extract_document_ocr_data

    ocr_result = extract_document_ocr_data(pdf_bytes, ".pdf")
    ocr_text = str(ocr_result.get("text") or "")
    ocr_pages = ocr_result.get("pages") or []
    if not ocr_text.strip() and not any(native.strip() for native in native_texts):
        raise PdfAnalysisError("OCR returned no text")
    combined_pages = []
    for index, native_page in enumerate(pages):
        ocr_page = next((
            page for page in ocr_pages
            if int(page.get("page") or 0) == int(native_page.get("page") or 0)
        ), None)
        if ocr_page is None:
            combined_pages.append(native_page)
            continue
        combined_page = {
            **ocr_page,
            **{key: value for key, value in native_page.items() if key in {"width", "height"}},
        }
        combined_page["items"] = _merge_document_items(
            ocr_page.get("items"), native_page.get("items"),
        )
        combined_pages.append(combined_page)
    text = "\n".join(native_texts).strip()
    combined_text = "\n".join(
        _layout_document_text(page) for page in combined_pages
    ).strip()
    return {
        "page_count": total_page_count,
        "pages": combined_pages,
        "ocr_pages": ocr_pages or pages,
        "text": combined_text,
        "text_source": "text_and_pp_structure" if text and ocr_text else (
            "ocr" if ocr_text else "text"
        ),
    }


def analyze_pdf_shipping_document(pdf_bytes, locale="zh-CN"):
    extracted = extract_pdf_ocr_document(pdf_bytes, locale)
    combined_pages = extracted["pages"]
    combined_text = extracted["text"]
    analysis = analyze_shipping_document_text(combined_text, combined_pages)
    if analysis["category"] == "bill_of_lading":
        from docs_analysis.bill_of_lading_ocr import enrich_bill_of_lading
        # PDF points and OCR pixels must not be mixed for spatial grouping.
        analysis = enrich_bill_of_lading(analysis, extracted["ocr_pages"])
    elif analysis["category"] == "certificate_of_origin":
        from docs_analysis.image_analysis import extract_coo_document
        analysis = enrich_origin_certificate(
            analysis, extract_coo_document(pdf_bytes, ".pdf")
        )
    elif analysis["category"] == "phytosanitary_certificate":
        from docs_analysis.image_analysis import extract_phytosanitary_document
        from docs_analysis.phytosanitary_ocr import enrich_phytosanitary_certificate

        analysis = enrich_phytosanitary_certificate(
            analysis, extract_phytosanitary_document(pdf_bytes, ".pdf")
        )
    from docs_analysis.vision_analysis import review_missing_fields
    analysis = review_missing_fields(analysis, combined_pages)
    from docs_analysis.llm.ollama_client import analyze_document_with_qwen
    analysis["qwen"] = analyze_document_with_qwen(
        combined_text, pages=combined_pages,
    )
    analysis["source"] = "pdf"
    analysis["page_count"] = extracted["page_count"]
    analysis["text_source"] = extracted["text_source"]
    return analysis


def run_streamlit_app():
    import streamlit as st

    locale = st.session_state.get("pdf_language", "zh-CN")
    st.set_page_config(
        page_title=translate(locale, "pdf.title"), page_icon="📄", layout="wide"
    )
    locale = st.selectbox(
        translate(locale, "language.label"),
        ("zh-CN", "en"),
        format_func=lambda value: translate(
            value, "language.chinese" if value == "zh-CN" else "language.english"
        ),
        key="pdf_language",
    )
    st.title(translate(locale, "pdf.title"))
    st.write(translate(locale, "pdf.upload_intro"))

    uploaded_file = st.file_uploader(
        translate(locale, "pdf.upload"), type="pdf")
    if uploaded_file is None:
        return

    pdf_bytes = uploaded_file.getvalue()
    preview, analysis = st.columns(2)

    with preview:
        st.subheader(translate(locale, "pdf.preview"))
        pdf_data = base64.b64encode(pdf_bytes).decode("utf-8")
        st.markdown(
            f'<iframe src="data:application/pdf;base64,{pdf_data}" '
            'width="100%" height="700" type="application/pdf"></iframe>',
            unsafe_allow_html=True,
        )

    try:
        page_count, text = extract_pdf_text(pdf_bytes, locale)
    except PdfAnalysisError as error:
        st.error(str(error))
        return

    with analysis:
        st.subheader(translate(locale, "pdf.results"))
        st.metric(translate(locale, "pdf.pages"), page_count)
        st.metric(translate(locale, "pdf.characters"), len(text))
        st.metric(translate(locale, "pdf.words"),
                  len(re.findall(r"\b[\w'-]+\b", text)))
        if text:
            st.text_area(translate(locale, "pdf.extracted_text"),
                         text, height=500)
            tokens = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", text.lower())
            frequent = Counter(token for token in tokens if len(
                token) > 1).most_common(10)
            if frequent:
                words = ", ".join(
                    f"{word} ({count})" for word, count in frequent)
                st.write(translate(locale, "pdf.frequent_words", words=words))
        else:
            st.info(translate(locale, "pdf.no_text"))


if __name__ == "__main__":
    run_streamlit_app()
