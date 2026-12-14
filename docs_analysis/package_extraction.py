import re


def extract_package_pairs(description):
    pattern = (
        r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)[ \t\r\n]+"
        r"(BALES?|BAGS?|PACKAGES?|PALLETS?|CASES?|CARTONS?)\b"
    )
    pairs = set()
    for match in re.finditer(pattern, description or "", re.IGNORECASE):
        number = match.group(1).replace(",", "")
        if int(number) == 0:
            continue
        unit = match.group(2).upper()
        if not unit.endswith("S"):
            unit += "S"
        pairs.add((str(int(number)), unit))
    return pairs


def coo_package_pairs(marks, description):
    return extract_package_pairs(marks) | extract_package_pairs(description)
