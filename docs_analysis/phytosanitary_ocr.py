import re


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
    for candidate in red_certificate_candidates(red_lines):
        pattern = (
            r"(?im)^[ \t]*NO(?:\.|[ \t]*[:：])[ \t]*"
            + re.escape(candidate)
            + r"[ \t]*/[ \t]*([A-Z]{1,8})(?![A-Z0-9])"
        )
        suffixes = re.findall(pattern, analysis.get("text") or "")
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
