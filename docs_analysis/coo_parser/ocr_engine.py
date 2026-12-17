from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

def export_excel(data, output_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "COO Fields"
    ws.append(["Field", "Value", "Review"])
    rows = []

    def walk(prefix, value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k in {"raw_ocr_by_region", "ocr_items_by_region", "quality"}:
                    continue
                walk(f"{prefix}.{k}" if prefix else k, v)
        elif isinstance(value, list):
            for i, v in enumerate(value):
                walk(f"{prefix}[{i}]", v)
        else:
            rows.append((prefix, "" if value is None else str(value), "Check against original"))

    walk("", data)
    for row in rows:
        ws.append(row)

    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 90
    ws.column_dimensions["C"].width = 28
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    raw = wb.create_sheet("Raw OCR")
    raw.append(["Region", "OCR text"])
    for region, text in data.get("raw_ocr_by_region", {}).items():
        raw.append([region, text])
    raw.column_dimensions["A"].width = 30
    raw.column_dimensions["B"].width = 110
    for row in raw.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
