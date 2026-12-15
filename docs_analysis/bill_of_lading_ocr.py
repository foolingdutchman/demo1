"""Locate bill fields in the first page's positioned OCR, without a fixed form."""

import re
from decimal import Decimal
from typing import NamedTuple

from docs_analysis.package_extraction import extract_package_pairs
from docs_analysis.vision_analysis import FIELD_VALIDATORS


_HEADINGS = {
    "bill_number": r"(?:BILL\s*OF\s*LADING|B\s*/?\s*L)\s*\.?\s*(?:NUMBER|NO\.?|#)",
    "shipper": r"SHIPPER(?!['\u2019]S|:\s*LOAD)",
    "consignee": r"CONSIGNEE",
    "notify": r"NOTIFY\s*PARTY",
    "vessel_voyage": r"VESSEL?\s*[/&]?\s*[VW]OY(?:AGE|\.)(?:\s*(?:NUMBER|NO\.?))?",
    "vessel": r"(?:OCEAN\s+)?VESSEL(?:\s+NAME)?(?:\s*\(SEE CLAUSE[^)]*\))?",
    "voyage": r"VOYAGE(?:\s*(?:NUMBER|NO\.?|#))?",
    "loading": r"PORT\s*OF\s*LOADING",
    "discharge": r"PORT\s*OF\s*DISCHARGE",
    "receipt": r"PLACE\s*OF\s*RECEIPT",
    "delivery": r"(?:FINAL\s+)?PLACE\s*OF\s*DELIVERY",
    "marks": r"(?:CONTAINER\s*/\s*)?MARKS\s*(?:AND|&)\s*NOS?\.?",
    "packages": r"(?:QUANTITY\s*/\s*NUMBER OF|NO AND KIND|NUMBER OF PACKAGES)",
    "description": r"(?:(?:KIND OF|NUMBER AND KIND OF) PACKAGES;\s*)?DESCRIPTION(?: OF (?:PACKAGES AND )?GOODS)?",
    "package_total": r"TOTAL NO\.?\s*OF\s+(?:BAGS|BALES|PACKAGES)",
    "freight": r"FREIGHT\s*PREPAID",
    "weight": r"WEIGHT$",
    "gross": r"GROSS\s*WEIGHT",
    "net": r"NET\s*WEIGHT",
    "issue": r"PLACE OF ISSUE DATE|(?:PLACE\s*(?:AND|&)\s*)?DATE\s*(?:OF\s*)?ISSUE",
    "on_board": r"(?:SHIP(?:PED)?\s*)?ON\s*BOARD\s*DATE",
    "containers": r"CNTR\s*NO\.?",
    "separator": r"BOOKING|EXPORT REFERENCES?|PRE[- ]?CARRIAGE|FREIGHT|NUMBER OF ORIGINAL|"
                 r"MERCHANT DECLARED|PARTICULARS (?:AS|FURNISHED)|TARE|ADDITIONAL CLAUSES|"
                 r"IN WITNESS|SIGNED FOR|SEAL NO\.?|SZ/TY|QTY|PKG TYPE|MEASUR\w*|"
                 r"CONTINUED ON|CARRIER.S RECEIPT",
}
_HEADER = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _HEADINGS.items()), re.I)
_DATE = re.compile(r"\b(?:\d{1,2}[- /.](?:[A-Z]{3,9}|\d{1,2})[- /.]\d{4}|\d{4}[-/.]\d{2}[-/.]\d{2})\b", re.I)


class Line(NamedTuple):
    x: float
    y: float
    right: float
    bottom: float
    text: str

    @property
    def center(self):
        return (self.x + self.right) / 2


def _regions(page):
    width, height = page.get("width"), page.get("height")
    if not width or not height:
        return {}, {}
    lines = []
    for item in page.get("items", []):
        box = item.get("bbox")
        if box and len(box) == 4 and 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height:
            lines.append(Line(box[0] / width, box[1] / height, box[2] / width, box[3] / height,
                              item["text"].strip()))
    lines.sort(key=lambda line: (line.y, line.x))
    anchors = {}
    for line in lines:
        match = _HEADER.match(line.text)
        if not match or line.text[match.end():][:1].isalnum():
            continue
        key = match.lastgroup
        # Repeated inline weights in a description belong to the goods, not a new column.
        if key in {"gross", "net"} and re.search(r"\d", line.text):
            continue
        anchors[line] = (key, line.text[match.end():].strip(" :\uff1a*"))
    boxes, raw = {}, {}
    for head, (key, inline) in anchors.items():
        if key == "separator" or (key in raw and key != "bill_number"):
            continue
        if key == "bill_number" and key in raw:
            key = f"bill_number_{1 + sum(k.startswith('bill_number') for k in raw)}"
        row = max(.004, (head.bottom - head.y) * .60)
        goods_column = key in {"description", "marks", "gross", "packages", "containers"}
        header_band = max(row, .016) if goods_column else row
        if key == "description":
            header_band = max(header_band, .022)
        wide = key in {"shipper", "consignee", "notify", "description", "issue"}
        left = max(0, head.x - .12)
        right = min(1, head.right + (.38 if wide else .14))
        if key.startswith("bill_number"):
            right = min(1, head.right + .24)
        for other in anchors:
            if abs(other.y - head.y) <= header_band:
                if other.right <= head.x:
                    left = max(left, (other.right + head.x) / 2)
                if other.x >= head.right:
                    right = min(right, other.x if key == "issue" else (head.right + other.x) / 2)
        depth = .10 if wide else .035
        if goods_column:
            depth = .34
        bottom = min(1, head.y + depth)
        for other in anchors:
            if other.y > head.y + header_band and (left <= other.center < right or head.x <= other.x < head.right):
                bottom = min(bottom, other.y)
        inline_limit = right if key == "issue" or key.startswith("bill_number") else head.right + .14
        members = [
            line for line in lines if line not in anchors
            and left <= line.center < right and line.y < bottom
            and (line.y > head.y + row or (abs(line.y - head.y) <= row and head.right <= line.x < inline_limit))
        ]
        if key in {"gross", "net", "weight"} and members:
            first_y = members[0].y
            members.sort(key=lambda line: (max(0, line.y - first_y - row), line.x))
        top = min([head.y, *(line.y for line in members)])
        boxes[key] = [round(v, 5) for v in (left, top, right, bottom)]
        raw[key] = "\n".join(filter(None, [inline, *(line.text for line in members)]))
    return boxes, raw


def _fields(raw):
    fields = {}
    for key, field in (("loading", "PORT_OF_LOADING"), ("discharge", "PORT_OF_DISCHARGE"),
                       ("vessel", "VESSEL"), ("voyage", "VOYAGE_NUMBER")):
        value = raw.get(key, "").partition("\n")[0]
        if field == "VOYAGE_NUMBER":
            if re.fullmatch(r"(?=.*\d)[A-Z0-9/-]{1,24}", value, re.I):
                fields[field] = value
        elif re.fullmatch(r"[A-Z][A-Z0-9 ,.'()/&-]{1,60}", value, re.I):
            fields[field] = value
    combined = raw.get("vessel_voyage", "").replace("\n", " ")
    match = re.fullmatch(r"([A-Z][A-Z0-9 .'&-]+?)\s*[/ ]\s*((?=\S*\d)[A-Z0-9-]{2,24})", combined, re.I)
    if not match:
        match = re.fullmatch(r"([A-Z]{4,})(\d{3,5}[NESW])", combined, re.I)
    if match:
        fields["VESSEL"], fields["VOYAGE_NUMBER"] = match.groups()
    for key, field in (("issue", "ISSUE_DATE"), ("on_board", "DEPARTURE_DATE")):
        match = _DATE.search(raw.get(key, ""))
        if match:
            fields[field] = match.group()
    goods = raw.get("description", "")
    # Container rows are not shipment totals.
    for key, field in (("gross", "GROSS_WEIGHT"), ("net", "BL_NET_WEIGHT")):
        weights = set(re.findall(rf"{key}\s*WEIGHT\s*[:\uff1a]?\s*(\d[\d,.]*)\s*KGS?\b", goods, re.I))
        column = raw.get(key, "").strip()
        if key == "gross" and not column and "SAID TO CONTAIN" in goods.upper():
            column = raw.get("weight", "")
        match = re.match(r"(?:\(KGS?\)\s*(\d[\d,.]*)|(\d[\d,.]*)\s*\(?KGS?\)?)(?:\n|$)", column, re.I)
        if match and not re.search(r"^\d[\d,.]*\s*\(?KGS?\)?$", column[match.end():], re.I | re.M):
            weights.add(match.group(1) or match.group(2))
        valid = [value for value in weights if re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", value)]
        if valid and len({Decimal(value.replace(",", "")) for value in valid}) == 1:
            fields[field] = min(valid, key=lambda value: (len(value), value))
            fields["WEIGHT_UNIT"] = "KGS"
    return fields


def _package_totals(raw):
    goods = raw.get("description", "")
    totals = set()
    for line in goods.splitlines():
        if re.search(r"\b(?:OF|SAID TO CONTAIN)\b|^[\d,]+\s+(?:BAGS|BALES),\s*(?!COMPRESSED\b)[A-Z]", line, re.I):
            totals.update(extract_package_pairs(line))
    totals.update(extract_package_pairs(raw.get("package_total", "")))
    # Some forms repeat the shipment count below the freight terms, outside the container list.
    for line in raw.get("freight", "").splitlines():
        match = re.fullmatch(r"([\d,]+)\.0+\s*(BAGS|BALES)", line, re.I)
        if match:
            totals.update(extract_package_pairs(" ".join(match.groups())))
    return totals or extract_package_pairs(raw.get("packages", ""))


def enrich_bill_of_lading(analysis, pages):
    boxes, raw = _regions(pages[0] if pages else {})
    result = {"raw_ocr_by_region": raw, "regions": boxes, "fields": {}}
    analysis["obl_parser"] = result
    if len(raw) < 2:
        result["review_reason"] = "insufficient_headings"
        return analysis
    regional = _fields(raw)
    result["fields"] = regional
    fields, waybill = analysis["fields"], analysis["waybill"]
    numbers = set()
    for key, text in raw.items():
        if key.startswith("bill_number"):
            number = text.partition("\n")[0].upper()
            if FIELD_VALIDATORS["BL_NUMBER"].fullmatch(number) or re.fullmatch(r"\d{8,12}", number):
                numbers.add(number)
    if len(numbers) == 1:
        regional["BL_NUMBER"] = next(iter(numbers))
    numbers.update(str(source["BL_NUMBER"]).strip().upper() for source in (fields, waybill)
                   if source.get("BL_NUMBER"))
    if len(numbers) > 1:
        result["conflicting_fields"] = ["BL_NUMBER"]
        result["bill_number_candidates"] = sorted(numbers)
        fields.pop("BL_NUMBER", None)
        waybill["BL_NUMBER"] = ""
    if numbers:
        analysis.get("suggested_fields", {}).pop("BL_NUMBER", None)
    pairs = _package_totals(raw)
    withheld = []
    if len(pairs) == 1:
        regional["PACK_NUMBER"], regional["PACK_UNIT"] = next(iter(pairs))
    elif pairs:
        result["package_candidates"] = sorted(f"{number} {unit}" for number, unit in pairs)
        withheld.extend(["PACK_NUMBER", "PACK_UNIT"])
    # Repeated container rows on a continuation form are not whole-bill values.
    if any(re.search(r"CONTINUED ON NEXT SHEET", item["text"], re.I) for item in pages[0]["items"]):
        if not pairs and "packages" in raw:
            withheld.extend(["PACK_NUMBER", "PACK_UNIT"])
        if "gross" in raw and "GROSS_WEIGHT" not in regional:
            withheld.append("GROSS_WEIGHT")
    if withheld:
        result["withheld_fields"] = withheld
        for field in withheld:
            fields.pop(field, None)
            waybill[field] = ""
    complete_kg = "GROSS_WEIGHT" in regional and "BL_NET_WEIGHT" in regional
    for field, value in regional.items():
        if field == "BL_NUMBER" and len(numbers) > 1:
            continue
        if field in {"GROSS_WEIGHT", "BL_NET_WEIGHT", "WEIGHT_UNIT"}:
            if not complete_kg and str(fields.get("WEIGHT_UNIT") or "").upper() not in {"", "KG", "KGS"}:
                continue
        fields[field] = waybill[field] = value
        if field.lower() in fields:
            fields[field.lower()] = value
    return analysis
