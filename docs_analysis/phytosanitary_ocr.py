import re

from docs_analysis.package_extraction import extract_package_pairs


def sudan_phyto_regions(form):
    import cv2
    from docs_analysis.coo_parser.boundary_detector import _snap_line

    gray = cv2.cvtColor(form, cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 130, 255, cv2.THRESH_BINARY_INV)[1]
    h, w = mask.shape
    split = _snap_line(mask[:int(.30 * h)].T, .465)
    left = mask[:, :int(.44 * w)]
    importer, conveyance, manifest, entry, goods, footer, declaration, end = (
        _snap_line(left, y) for y in (.11, .203, .256, .31, .36, .635, .82, .93)
    )
    # The goods columns lack vertical rules. Skip their multilingual heading row.
    data = goods + .052
    return {
        "exporter": (0, 0, split, importer),
        "importer": (0, importer, split, conveyance),
        "conveyance": (0, conveyance, split, manifest),
        "manifest": (0, manifest, split, entry),
        "certificate_header": (split, .225, 1, entry + .007),
        "point_of_entry": (0, entry, .45, goods),
        "destination": (.45, entry, 1, goods),
        "origin": (0, data, .195, .534),
        "weight": (.19, data, .409, .534),
        "packages": (.407, data, .608, .534),
        "botanical_name": (.61, data, .78, .534),
        "product": (.78, data, 1, .534),
        "treatment": (0, footer, split, declaration),
        "declaration": (0, declaration, split, end),
        "issue": (split, footer, 1, .745),
        "signature_stamp": (split, .745, 1, end),
    }


def _unique(pattern, text, flags=re.I | re.M):
    values = set(re.findall(pattern, text, flags))
    return next(iter(values)) if len(values) == 1 else None


def _region_fields(text):
    manifest = text["manifest"]
    bill = _unique(
        r"\bB[ \t]*/?[ \t]*L[ \t.]*NO[.:： \t]*\s*"
        r"(?=[A-Z0-9/_.-]*[A-Z])(?=[A-Z0-9/_.-]*\d)([A-Z0-9][A-Z0-9/_.-]{3,34})\b",
        manifest,
    )
    ship = _unique(r"^([A-Z][A-Z .'-]+?) +((?=[A-Z0-9/-]*\d)[A-Z0-9/-]+)$", text["conveyance"])
    if not ship:
        ship = _unique(r"^([A-Z]{3,})(\d{2,}[A-Z])$", text["conveyance"])
    pairs = extract_package_pairs(text["packages"])
    count, unit = next(iter(pairs)) if len(pairs) == 1 else (None, None)
    weight = r"\s*[:：]?\s*(\d[\d,]*(?:\.\d+)?)\s*KGS?\b"
    return {
        "bl_no": bill,
        "vessel": ship[0] if ship else None,
        "voyage_number": ship[1] if ship else None,
        "point_of_entry": _unique(r"^(?!POINT OF ENTRY)([A-Z][A-Z .'-]{3,})$", text["point_of_entry"]),
        "destination": _unique(r"^([A-Z]{4,})$", text["destination"]),
        "country_of_origin": _unique(r"^([A-Z][A-Z ]{3,})$", text["origin"]),
        "product": _unique(r"^([A-Z][A-Z ]{3,})$", text["product"]),
        "botanical_name": _unique(r"^([A-Z][A-Z .]+)$", text["botanical_name"]),
        "package_number": count, "package_unit": unit,
        "net_weight_kg": _unique(r"\b(?:N\.?\s*W\.?|NET(?:\s*WEIGHT)?)" + weight, text["weight"]),
        "gross_weight_kg": _unique(r"\b(?:G\.?\s*W\.?|GROSS(?:\s*WEIGHT)?)" + weight, text["weight"]),
        "treatment_date_raw": _unique(r"\b(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})\b", text["treatment"]),
        "issue_place": _unique(r"^([A-Z]{4,}(?: [A-Z]+)*)$", text["issue"], re.M),
        "issue_date_raw": _unique(r"\b(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})\b", text["issue"]),
    }


def parse_phytosanitary_document(image, engine):
    from docs_analysis.coo_parser.boundary_detector import rectify_document
    from docs_analysis.coo_parser.parser import crop_region

    def read(crop):
        return [item["text"].strip() for item in engine.recognize(crop) if item["text"].strip()]

    def full_page(reason):
        masked = red_text_image(image)
        return {
            "lines": read(masked) if masked is not None else [],
            "phyto_parser": {"template": None, "review_reason": reason},
        }

    try:
        form, confidence = rectify_document(image)
    except RuntimeError as exc:
        return full_page(str(exc))

    regions = sudan_phyto_regions(form)
    text = {}
    for name, box in regions.items():
        crop = crop_region(form, box)
        if not crop.size:
            return full_page("Invalid form separators")
        text[name] = "\n".join(read(crop))
    if not re.search(r"phytosanitary|certificate", text["certificate_header"], re.I):
        return full_page("Certificate header not found in the Sudan form")
    masked = red_text_image(crop_region(form, (.45, .269, .72, .318)))
    return {
        "lines": read(masked) if masked is not None else [],
        "phyto_parser": {
            "template": "sudan_phyto_v1", "boundary_confidence": round(confidence, 4),
            "regions": regions, "raw_ocr_by_region": text, "fields": _region_fields(text),
        },
    }


def enrich_phytosanitary_certificate(analysis, result):
    parser = result["phyto_parser"]
    analysis["phyto_parser"] = parser
    apply_red_certificate_number(analysis, result["lines"])
    if not parser.get("template"):
        return analysis
    fields = parser["fields"]
    fields["certificate_number"] = analysis["fields"].get("certificate_number")
    number = fields["bl_no"]
    current = analysis["fields"].get("BL_NUMBER")
    if number and current and number.upper() != current.upper():
        analysis["fields"].pop("BL_NUMBER")
        parser["conflicting_fields"] = ["BL_NUMBER"]
    elif number:
        analysis["fields"]["BL_NUMBER"] = current or number
        if analysis.get("suggested_fields"):
            analysis["suggested_fields"].pop("BL_NUMBER", None)
    return analysis


def has_phytosanitary_heading(text):
    return bool(re.search(
        r"(?im)^[ \t]*(?:phytosanitary[ \t]+certificate\b|植检证|植物检疫证书)",
        text,
    ))


def red_text_image(image):
    import cv2
    import numpy as np

    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 100, 80), (10, 255, 255))
    mask |= cv2.inRange(hsv, (170, 100, 80), (179, 255, 255))
    if not np.any(mask):
        return None
    return cv2.cvtColor(255 - mask, cv2.COLOR_GRAY2BGR)


def red_certificate_candidates(lines):
    candidates = set()
    for line in lines:
        value = re.sub(
            r"^\s*(?:NO(?:\.|[ \t]+|[:：])|NUMBER(?:[ \t]+|[:：]))[ \t]*[:：]?[ \t]*",
            "", str(line), flags=re.IGNORECASE,
        )
        value = value.strip()
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_.-]{2,}", value)
            and re.search(r"\d", value)
            and not re.fullmatch(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4}", value)
        ):
            candidates.add(value)
    return sorted(candidates)


def apply_red_certificate_number(analysis, red_lines):
    candidates = set()
    regions = (analysis.get("phyto_parser") or {}).get("raw_ocr_by_region", {})
    text = "\n".join([analysis.get("text") or "", regions.get("certificate_header", "")])
    for candidate in red_certificate_candidates(red_lines):
        pattern = (
            r"(?im)^[ \t]*NO(?:\.|[ \t]*[:：])[ \t]*"
            + re.escape(candidate)
            + r"[ \t]*/[ \t]*([A-Z]{1,8})(?![A-Z0-9])"
        )
        suffixes = re.findall(pattern, text)
        if suffixes:
            candidates.update(f"{candidate}/{suffix}" for suffix in suffixes)
        else:
            candidates.add(candidate)
    candidates = sorted(candidates)
    analysis["fields"].pop("certificate_number", None)
    if len(candidates) == 1:
        analysis["fields"]["certificate_number"] = candidates[0]
        analysis["red_certificate_status"] = "recognized"
    else:
        analysis["red_certificate_status"] = "ambiguous" if candidates else "missing"
    analysis["red_certificate_candidates"] = candidates
    return analysis
