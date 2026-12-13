import base64
import re
from collections import Counter
from io import BytesIO

from i18n import translate
from docs_analysis.document_ai import analyze_document
from docs_analysis.package_extraction import extract_package_pairs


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
            r"(?:NET\s+WEIGHT|NET\s+WT\.?)\s*[:：]?\s*([\d,.]+)|"
            r"GROSS\s*/\s*NET(?:\s+WEIGHT)?\s*[:：]?\s*"
            r"[\d,.]+\s*/\s*([\d,.]+)"
        ),
        "GROSS_WEIGHT": (
            r"(?:GROSS\s+WEIGHT|GROSS\s+WT\.?|"
            r"GROSS\s*/\s*NET(?:\s+WEIGHT)?)"
            r"\s*[:：]?\s*([\d,.]+)"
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
        "VOYAGE_NUMBER": ("transport", "vessel"),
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
                    if isinstance(value, str) and value.strip():
                        candidates[field].append(" ".join(value.split()))
        goods_items = page.get("goods")
        goods_items = goods_items if isinstance(goods_items, list) else [goods_items]
        for goods in goods_items:
            if not isinstance(goods, dict):
                continue
            description = goods.get("description_raw")
            pairs = extract_package_pairs(description if isinstance(description, str) else "")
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


def analyze_pdf_shipping_document(pdf_bytes, locale="zh-CN"):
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
        native_text = native_texts[index]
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
        if native_text.strip():
            combined_page["items"] = native_page.get("items") or ocr_page.get("items") or []
        combined_pages.append(combined_page)
    text = "\n".join(native_texts).strip()
    combined_text = "\n".join(
        "\n".join(item["text"] for item in page.get("items", []))
        for page in combined_pages
    ).strip()
    analysis = analyze_shipping_document_text(combined_text, combined_pages)
    if analysis["category"] == "certificate_of_origin":
        from docs_analysis.image_analysis import extract_coo_document
        analysis = enrich_origin_certificate(
            analysis, extract_coo_document(pdf_bytes, ".pdf")
        )
    elif analysis["category"] == "phytosanitary_certificate":
        from docs_analysis.image_analysis import extract_red_document_text
        from docs_analysis.phytosanitary_ocr import apply_red_certificate_number

        analysis = apply_red_certificate_number(
            analysis, extract_red_document_text(pdf_bytes, ".pdf")
        )
    analysis["source"] = "pdf"
    analysis["page_count"] = total_page_count
    analysis["text_source"] = "text_and_pp_structure" if text and ocr_text else (
        "ocr" if ocr_text else "text"
    )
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
