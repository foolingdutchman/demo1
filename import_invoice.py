from decimal import Decimal, InvalidOperation
from html import escape
from io import BytesIO
from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus.doctemplate import LayoutError

import purchase_contract


TEMPLATE_PATH = Path(__file__).with_name("templates") / "import_invoice_template.md"


class InvoiceGenerationError(ValueError):
    pass


class InvalidInvoiceWeight(InvoiceGenerationError):
    pass


def waybill_weight_tons(waybill, field="BL_NET_WEIGHT"):
    raw = str(waybill.get(field) or "").strip()
    unit = str(waybill.get("WEIGHT_UNIT") or "").strip().upper()
    if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", raw):
        raise InvalidInvoiceWeight("Invalid waybill net weight")
    try:
        weight = Decimal(raw.replace(",", ""))
    except InvalidOperation as error:
        raise InvalidInvoiceWeight("Invalid waybill net weight") from error
    if not weight.is_finite() or weight <= 0:
        raise InvalidInvoiceWeight("Invalid waybill net weight")
    if unit in {"KG", "KGS", "KILO", "KILOS"}:
        return weight / Decimal(1000)
    if unit in {"MT", "MTS", "TON", "TONS"}:
        return weight
    raise InvalidInvoiceWeight("Unsupported waybill weight unit")


def build_invoice_context(order, waybill, username, profile, party_role="direct"):
    quantity = waybill_weight_tons(waybill)
    try:
        contract = purchase_contract.build_contract_context(
            order, username, profile, party_role
        )
        price = Decimal(str(order["supplier_price_usd_per_ton"]))
    except (purchase_contract.ContractGenerationError, KeyError, InvalidOperation) as error:
        raise InvoiceGenerationError("Invalid invoice order data") from error

    def value(key):
        return str(waybill.get(key) or "").strip() or "—"

    quantity_text = format(quantity, "f")
    if "." in quantity_text:
        quantity_text = quantity_text.rstrip("0").rstrip(".")
    if contract["product_code"] == "COTTON":
        display_price = Decimal(format(price / purchase_contract.USD_PER_TON_PER_USC_LB, ".12g"))
        price_text = format(display_price, "f")
        if "." in price_text:
            price_text = price_text.rstrip("0").rstrip(".")
    else:
        price_text = format(price, "f")
    return {
        **contract,
        "coo_invoice_date": value("COO_INVOICE_DATE"),
        "coo_invoice_no": value("COO_INOVICE_NUMBER"),
        "bl_no": value("BL_NUMBER"),
        "vessel_voyage_no": value("VOYAGE_NUMBER"),
        "pack_unit": value("PACK_UNIT"),
        "unit_price": price_text,
        "quantity_unit": "MT",
        "quantity": quantity_text,
        "total_amount": f"{quantity * price:,.2f}",
    }


def render_invoice_text(order, waybill, username, profile, party_role="direct", template_text=None):
    try:
        template = template_text if template_text is not None else TEMPLATE_PATH.read_text(encoding="utf-8")
        rendered = template.format(**build_invoice_context(order, waybill, username, profile, party_role)).strip()
    except OSError as error:
        raise InvoiceGenerationError("Import invoice template is unavailable") from error
    except (KeyError, ValueError) as error:
        if isinstance(error, InvoiceGenerationError):
            raise
        raise InvoiceGenerationError("Import invoice template is invalid") from error
    if not rendered or re.search(r"\{[^{}]+\}", rendered):
        raise InvoiceGenerationError("Import invoice template is invalid")
    return rendered


def build_invoice_pdf(order, waybill, username, profile, party_role="direct"):
    text = render_invoice_text(order, waybill, username, profile, party_role)
    return build_document_pdf(text, "Commercial Invoice")


def build_document_pdf(text, document_title):
    font = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    body = ParagraphStyle("InvoiceBody", fontName=font, fontSize=9, leading=13)
    title = ParagraphStyle("InvoiceTitle", parent=body, fontSize=18, leading=24, alignment=TA_CENTER)
    cell_style = ParagraphStyle("InvoiceCell", parent=body, fontSize=8, leading=11)

    def paragraph(value, style):
        return Paragraph(escape(value.strip()), style)

    def make_table(rows, repeat_rows=0):
        table = Table(rows, colWidths=[155, 110, 100, 146], repeatRows=repeat_rows)
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        return table

    lines = text.splitlines()
    flowables = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if line.startswith("|"):
            rows = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                cells = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
                    if len(cells) > 4:
                        raise InvoiceGenerationError("Import invoice table must have four columns")
                    cells.extend([""] * (4 - len(cells)))
                    rows.append([paragraph(cell, cell_style) for cell in cells])
                index += 1
            if not rows or any(len(row) != 4 for row in rows):
                raise InvoiceGenerationError("Import invoice table must have four columns")
            flowables.append(make_table(rows, repeat_rows=1))
            continue
        if "\t" in line:
            cells = re.split(r"\t[ \t]*| {2,}", line)
            if len(cells) == 4:
                rows = [[paragraph(cell, cell_style) for cell in cells]]
                index += 1
                while index < len(lines):
                    next_line = lines[index].strip()
                    next_cells = re.split(r"\t[ \t]*| {2,}", next_line)
                    if "\t" not in next_line or len(next_cells) != 4:
                        break
                    rows.append([paragraph(cell, cell_style) for cell in next_cells])
                    index += 1
                flowables.append(make_table(rows))
                continue
        if line:
            flowables.append(paragraph(line, title if index == 0 else body))
        else:
            flowables.append(Spacer(1, 6))
        index += 1
    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=42, rightMargin=42,
        topMargin=36, bottomMargin=40, title=document_title,
    )
    try:
        document.build(flowables)
    except LayoutError as error:
        raise InvoiceGenerationError("Import invoice content does not fit the page") from error
    return output.getvalue()
