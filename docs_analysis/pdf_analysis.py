import base64
import re
from collections import Counter
from io import BytesIO

from i18n import translate
from docs_analysis.package_extraction import extract_package_pairs
from docs_analysis.phytosanitary_ocr import has_phytosanitary_heading


PDF_EXTENSIONS = {".pdf"}
SHIPPING_DOCUMENT_KEYWORDS = {
    "bill_of_lading": (
        "bill of lading",
        "ocean bill",
        "b/l no",
        "bl no",
        "海运提单",
    ),
    "certificate_of_origin": (
        "certificate of origin",
        "origin certificate",
        "原产地证",
        "产地证",
    ),
    "fumigation_certificate": (
        "fumigation certificate",
        "certificate of fumigation",
        "fumigation treatment certificate",
        "熏蒸证",
        "熏蒸证明",
    ),
    "phytosanitary_certificate": (
        "phytosanitary certificate",
        "phytosanitary",
        "plant quarantine certificate",
        "植检证",
        "植物检疫证书",
    ),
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


def analyze_shipping_document_text(text):
    normalized = re.sub(r"\s+", " ", text or "").strip()
    lowered = normalized.lower()
    scores = {
        category: sum(lowered.count(keyword.lower()) for keyword in keywords)
        for category, keywords in SHIPPING_DOCUMENT_KEYWORDS.items()
    }
    category = max(scores, key=scores.get) if scores and max(
        scores.values()) else None
    for certificate in ("fumigation_certificate", "phytosanitary_certificate", "certificate_of_origin"):
        if scores[certificate]:
            category = certificate
            break
    if scores["phytosanitary_certificate"] and has_phytosanitary_heading(text or ""):
        category = "phytosanitary_certificate"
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
        "category_label": {
            None: "unrecognized",
            "bill_of_lading": "bill_of_lading",
            "certificate_of_origin": "certificate_of_origin",
            "fumigation_certificate": "fumigation_certificate",
            "phytosanitary_certificate": "phytosanitary_certificate",
        }[category],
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
    }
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
    page_count, text = extract_pdf_text(pdf_bytes, locale)
    needs_ocr = len(text.strip()) < 30
    try:
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(pdf_bytes))
        needs_ocr = needs_ocr or bool(
            reader.pages and getattr(reader.pages[0], "images", [])
        )
    except Exception:
        pass
    ocr_text = ""
    if needs_ocr:
        from docs_analysis.image_analysis import extract_document_ocr_text

        ocr_text = extract_document_ocr_text(pdf_bytes, ".pdf")
        if not ocr_text.strip() and not text.strip():
            raise PdfAnalysisError("OCR returned no text")
    combined_text = "\n".join(
        part for part in (text, ocr_text) if part.strip()
    ).strip()
    analysis = analyze_shipping_document_text(combined_text)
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
    analysis["page_count"] = page_count
    analysis["text_source"] = "text_and_ocr" if text and ocr_text else (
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
