from contextlib import closing
from copy import copy
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas

import db_manager
from business_managers import sale_manager
from business_managers.contract_maker import domestic_sale_contract
from business_managers.contract_maker.purchase_contract import DOCUMENT_FONT


TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "docs_template.xlsx"
PRODUCT_NAMES = {"cotton": "棉花", "sesame": "芝麻", "peanut": "花生", "peanut_meal": "花生粕"}
PRINT_MARGIN = 15 * mm
FOOTER_HEIGHT = 18


class TransferError(ValueError):
    pass


class TransferTemplateError(ValueError):
    pass


class TransferApprovalError(TransferError):
    pass


def _weight(value, unit):
    amount = sale_manager._waybill_net_weight_kg(value, unit)
    if amount is None:
        raise TransferError("Warehouse weight or unit is missing")
    return amount


def _packages(value):
    text = str(value if value is not None else "").strip().replace(",", "")
    if not re.fullmatch(r"\d{1,15}", text) or int(text) <= 0:
        raise TransferError("Invalid warehouse package count")
    return text


def _format_number(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def add_container_contract_amounts(order, waybills, sales):
    for waybill in waybills:
        receipt = waybill.get("warehouse_receipt")
        if not isinstance(receipt, dict) or not isinstance(receipt.get("containers"), list):
            continue
        matching_sales = [
            sale for sale in sales
            if any(item.get("bl_number") == waybill.get("BL_NUMBER")
                   for item in sale.get("waybills", []))
        ]
        for entry in receipt["containers"]:
            if not isinstance(entry, dict):
                continue
            try:
                weight = _weight(entry.get("net_weight"), receipt.get("weight_unit"))
            except (TransferError, sale_manager.SaleAllocationError):
                entry["purchase_amount"] = {"error": "invalid_weight"}
                entry["sales_amounts"] = {
                    str(sale["id"]): {"error": "invalid_weight"} for sale in matching_sales
                }
                continue
            with localcontext() as context:
                context.prec = 100
                try:
                    price = domestic_sale_contract._decimal(order.get("supplier_price_usd_per_ton"))
                    amount = (weight * price / Decimal(1000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    entry["purchase_amount"] = {"amount": format(amount, "f"), "currency": "USD"}
                except (domestic_sale_contract.SaleContractGenerationError, ArithmeticError):
                    entry["purchase_amount"] = {"error": "invalid_price"}
                sale_amounts = {}
                for sale in matching_sales:
                    try:
                        cny_per_kg, _, _ = domestic_sale_contract._contract_prices_per_kg(sale, order)
                        amount = (weight * cny_per_kg).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        sale_amounts[str(sale["id"])] = {"amount": format(amount, "f"), "currency": "CNY"}
                    except domestic_sale_contract.SaleContractExchangeRateError:
                        sale_amounts[str(sale["id"])] = {"error": "invalid_exchange_rate"}
                    except (domestic_sale_contract.SaleContractGenerationError, ArithmeticError):
                        sale_amounts[str(sale["id"])] = {"error": "invalid_price"}
                entry["sales_amounts"] = sale_amounts


def _render_pdf(values):
    try:
        workbook = load_workbook(TEMPLATE, data_only=False)
    except (OSError, KeyError, ValueError, BadZipFile, ParseError) as error:
        raise TransferTemplateError("Goods transfer template is unavailable") from error
    try:
        if "goods_transfer_notice" not in workbook:
            raise TransferTemplateError("Goods transfer template is unavailable")
        sheet = workbook["goods_transfer_notice"]
        last_row = max(24, sheet.max_row)
        replacements = {
            "{date}": values["date"],
            "{custodian}": values["custodian"],
            "{buyer_chinese}": values["buyer"],
            "{bl_no}": values["bl_number"],
            '{if from BL:"单号" else:"柜号"}': "单号" if values["full"] else "柜号",
            "{if from BL:bl_no else:container_no}": values["rows"][0]["number"],
            "{gross_weight}": values["rows"][0]["gross_weight"],
            "{net weight}": values["rows"][0]["net_weight"],
            "{pack_number}": values["rows"][0]["packages"],
            "{date+7 days}": values["storage_end"],
            "{seller_chinese}": values["seller"],
        }
        required = set(replacements)
        replacements["{product_chinese}"] = values["product"]
        found = set()
        for row in sheet.iter_rows(min_row=1, max_row=last_row, min_col=1, max_col=6):
            for cell in row:
                if not isinstance(cell.value, str):
                    continue
                text = cell.value
                for placeholder, replacement in replacements.items():
                    if placeholder in text:
                        found.add(placeholder)
                        text = text.replace(placeholder, replacement)
                if cell.coordinate == "B8":
                    text = text.replace("棉花", values["product"])
                if re.search(r"\{[^{}]+\}", text):
                    raise TransferTemplateError("Unknown placeholder in goods transfer template")
                cell.value = text
        if not required.issubset(found):
            raise TransferTemplateError("Incomplete goods transfer template")

        widths = [(sheet.column_dimensions[chr(65 + i)].width or 13) * 7 for i in range(6)]
        heights = [sheet.row_dimensions[i].height or 15 for i in range(1, last_row + 1)]
        page_width, page_height = A4
        content_margin = PRINT_MARGIN + 1
        scale = min(
            (page_width - 2 * content_margin) / sum(widths),
            (page_height - 2 * content_margin - FOOTER_HEIGHT) / sum(heights),
            1,
        )
        xs = [content_margin]
        for width in widths:
            xs.append(xs[-1] + width * scale)
        ys = [page_height - content_margin]
        for height in heights:
            ys.append(ys[-1] - height * scale)
        buffer = BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=A4)
        pages = [values["rows"][i:i + 4] for i in range(0, len(values["rows"]), 4)]
        for page_index, page_rows in enumerate(pages):
            for index in range(4):
                entry = page_rows[index] if index < len(page_rows) else None
                for column, key in enumerate(("number", "gross_weight", "net_weight", "packages"), 2):
                    cell = sheet.cell(11 + index, column)
                    cell.value = entry[key] if entry else None
                    if index:
                        cell.alignment = copy(sheet.cell(11, column).alignment)
            for row in sheet.iter_rows(min_row=1, max_row=last_row, min_col=1, max_col=6):
                for cell in row:
                    x1, x2 = xs[cell.column - 1], xs[cell.column]
                    y1, y2 = ys[cell.row - 1], ys[cell.row]
                    for region in sheet.merged_cells.ranges:
                        if cell.coordinate == region.start_cell.coordinate:
                            x2 = xs[min(region.max_col, 6)]
                            y2 = ys[min(region.max_row, last_row)]
                            break
                    for side, coords in (
                        (cell.border.top, (x1, y1, x2, y1)),
                        (cell.border.bottom, (x1, y2, x2, y2)),
                        (cell.border.left, (x1, y1, x1, y2)),
                        (cell.border.right, (x2, y1, x2, y2)),
                    ):
                        if side and side.style:
                            pdf.line(*coords)
                    if cell.value is None:
                        continue
                    text = str(cell.value)
                    if any(ord(char) < 32 for char in text):
                        raise TransferError("Transfer text cannot contain control characters")
                    if x2 == xs[cell.column]:
                        for column in range(cell.column + 1, 7):
                            if sheet.cell(cell.row, column).value is not None:
                                break
                            x2 = xs[column]
                    size = (cell.font.sz or 12) * scale
                    available = x2 - x1 - 6
                    text_width = pdfmetrics.stringWidth(text, DOCUMENT_FONT, size)
                    if text_width > available:
                        size *= available / text_width
                    if size < 6:
                        raise TransferError("Transfer text is too long to fit the notice")
                    pdf.setFont(DOCUMENT_FONT, size)
                    y = (y1 + y2) / 2 - size * 0.35
                    if cell.alignment.horizontal == "center":
                        pdf.drawCentredString((x1 + x2) / 2, y, text)
                    elif cell.alignment.horizontal == "right":
                        pdf.drawRightString(x2 - 3, y, text)
                    else:
                        pdf.drawString(x1 + 3, y, text)
            if len(pages) > 1:
                pdf.setFont(DOCUMENT_FONT, 9)
                pdf.drawCentredString(page_width / 2, PRINT_MARGIN + 3, f"第 {page_index + 1} / {len(pages)} 页")
            pdf.showPage()
        pdf.save()
        return buffer.getvalue()
    finally:
        workbook.close()


def create_transfer(user_id, order_id, number, fields):
    common = {"sale_id", "custodian", "date"}
    if fields.keys() not in (common | {"container_number"}, common | {"containers"}):
        raise TransferError("Invalid transfer fields")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", fields["sale_id"]) or int(fields["sale_id"]) >= 2**63:
        raise TransferError("Invalid sale")
    custodian = fields["custodian"].strip()
    if "containers" in fields:
        selected = fields["containers"]
        if (not isinstance(selected, list) or not selected
                or any(not isinstance(item, dict) or item.keys() != {"container_number"}
                       or not isinstance(item["container_number"], str) for item in selected)):
            raise TransferError("Invalid transfer fields")
        requested = [item["container_number"].strip() for item in selected]
        if not all(requested) or len(requested) != len(set(requested)):
            raise TransferError("Invalid transfer fields")
    else:
        container_number = fields["container_number"].strip()
        requested = [container_number] if container_number else []
    if not custodian or len(custodian) > 200 or any(ord(char) < 32 or char in "{}" for char in custodian):
        raise TransferError("Invalid custodian")
    try:
        notice_date = date.fromisoformat(fields["date"])
        if notice_date.isoformat() != fields["date"]:
            raise ValueError
        storage_end = notice_date + timedelta(days=7)
    except (ValueError, OverflowError) as error:
        raise TransferError("Invalid notice date") from error

    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """SELECT w.WAREHOUSE_RECEIPT_JSON, o.product, o.source_quotation_product
               FROM waybills w JOIN orders o ON o.id = w.order_id
               WHERE w.BL_NUMBER = ? AND w.order_id = ? AND o.user_id = ?""",
            (number, order_id, user_id),
        ).fetchone()
        sale = connection.execute(
            """SELECT s.*
               FROM sales s JOIN sale_waybills sw ON sw.sale_id = s.id
               WHERE s.id = ? AND s.user_id = ? AND sw.BL_NUMBER = ?
                 AND ? IN (
                     SELECT linked.order_id FROM sale_orders linked WHERE linked.sale_id = s.id
                     UNION ALL SELECT s.order_id WHERE NOT EXISTS (
                         SELECT 1 FROM sale_orders missing WHERE missing.sale_id = s.id
                     )
                 )""",
            (int(fields["sale_id"]), user_id, number, order_id),
        ).fetchone()
        if row is None or sale is None or not row["WAREHOUSE_RECEIPT_JSON"]:
            raise TransferError("Waybill, warehouse receipt or sale allocation not found")
        receipt = json.loads(row["WAREHOUSE_RECEIPT_JSON"])
        if not isinstance(receipt, dict):
            raise TransferError("Invalid warehouse receipt")
        containers = receipt.get("containers")
        if not isinstance(containers, list) or not containers or any(not isinstance(item, dict) for item in containers):
            raise TransferError("Warehouse receipt has no containers")
        numbers = [str(item.get("container_number") or "").strip() for item in containers]
        if any(not item for item in numbers) or len(set(numbers)) != len(numbers):
            raise TransferError("Invalid warehouse container numbers")
        existing = {
            item[0] for item in connection.execute(
                "SELECT container_number FROM goods_transfer_containers WHERE order_id = ? AND BL_NUMBER = ?",
                (order_id, number),
            )
        }
        invoiced = {
            item[0] for item in connection.execute(
                "SELECT container_number FROM sale_invoice_containers WHERE order_id = ? AND BL_NUMBER = ?",
                (order_id, number),
            )
        }
        eligible = set(numbers).intersection(invoiced).difference(existing)
        full = not requested or ("containers" in fields and set(requested) == set(numbers))
        if requested and (not set(requested).issubset(eligible)):
            raise TransferError("Container must be invoiced before transfer")
        if not requested and eligible != set(numbers):
            raise TransferError("Container must be invoiced before transfer")
        if full:
            if existing:
                raise TransferError("Part of this receipt was already transferred")
            affected = [item for item in numbers if item in eligible]
            entries = [{
                "number": number,
                "gross_weight": receipt.get("total_gross_weight"),
                "net_weight": receipt.get("total_net_weight"),
                "packages": receipt.get("total_package_count"),
            }]
        else:
            affected = [item for item in numbers if item in requested]
            if not affected:
                raise TransferError("Container not found or already transferred")
            entries = [{
                "number": str(item["container_number"]).strip(),
                "gross_weight": item.get("gross_weight"), "net_weight": item.get("net_weight"),
                "packages": item.get("package_count"),
            } for item in containers if str(item.get("container_number") or "").strip() in affected]
        try:
            pdf_rows = []
            net_kg = Decimal(0)
            for entry in entries:
                gross_kg = _weight(entry["gross_weight"], receipt.get("weight_unit"))
                entry_net = _weight(entry["net_weight"], receipt.get("weight_unit"))
                if gross_kg < entry_net:
                    raise TransferError("Gross weight is less than net weight")
                net_kg += entry_net
                pdf_rows.append({
                    "number": entry["number"], "gross_weight": _format_number(gross_kg),
                    "net_weight": _format_number(entry_net), "packages": _packages(entry["packages"]),
                })
        except sale_manager.SaleAllocationError as error:
            raise TransferError("Invalid weight") from error
        product = next((PRODUCT_NAMES[str(value).lower()] for value in (
            row["source_quotation_product"], row["product"],
        ) if value and str(value).lower() in PRODUCT_NAMES), None)
        if product is None and row["product"]:
            product = str(row["product"]).strip()
        if not product or len(product) > 100 or any(char in "{}\r\n" for char in product):
            raise TransferError("Invalid product name")
        seller = sale["seller_name"]
        if sale["seller_id"] == "default":
            profile = connection.execute("SELECT company_name_zh FROM users WHERE id = ?", (user_id,)).fetchone()
        else:
            profile = connection.execute(
                "SELECT company_name_zh FROM company_profiles WHERE id = ? AND user_id = ?",
                (sale["seller_id"], user_id),
            ).fetchone()
        if profile and profile[0]:
            seller = profile[0]
        values = {
            "date": notice_date.isoformat(), "storage_end": storage_end.isoformat(),
            "custodian": custodian, "buyer": sale["buyer_name"], "seller": seller,
            "bl_number": number, "rows": pdf_rows, "full": full, "product": product,
        }
        pdf = _render_pdf(values)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", affected[0] if not full and len(affected) == 1 else number).strip(".-")[:60] or "notice"
        filename = f"goods-transfer-{order_id}-{safe}.pdf"
        analysis = json.dumps({"category": "goods_transfer_notice", "fields": {}}, ensure_ascii=False)
        cursor = connection.execute(
            """INSERT INTO order_related_documents
               (order_id, user_id, filename, content_type, size_bytes, category,
                analysis_json, analysis_status, content)
               VALUES (?, ?, ?, 'application/pdf', ?, 'goods_transfer_notice', ?, 'complete', ?)""",
            (order_id, user_id, filename, len(pdf), analysis, sqlite3.Binary(pdf)),
        )
        document_id = cursor.lastrowid
        connection.execute(
            "INSERT INTO waybill_documents (related_document_id, BL_NUMBER) VALUES (?, ?)",
            (document_id, number),
        )
        cursor = connection.execute(
            """INSERT INTO goods_transfers
               (document_id, order_id, user_id, sale_id, BL_NUMBER, net_weight_kg)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (document_id, order_id, user_id, sale["id"], number, _format_number(net_kg)),
        )
        connection.executemany(
            """INSERT INTO goods_transfer_containers
               (transfer_id, order_id, BL_NUMBER, container_number) VALUES (?, ?, ?, ?)""",
            ((cursor.lastrowid, order_id, number, item) for item in affected),
        )
        return document_id


def approve_transfer(user_id, order_id, transfer_id, commit=False):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.row_factory = sqlite3.Row
        transfer = connection.execute(
            """SELECT g.*, s.unit_price, s.price_currency, s.currency, s.price_unit, s.fx_cny_per_usd,
                      s.product, o.pricing_inputs
               FROM goods_transfers g JOIN sales s ON s.id = g.sale_id
               JOIN orders o ON o.id = g.order_id
               WHERE g.id = ? AND g.order_id = ? AND g.user_id = ?""",
            (transfer_id, order_id, user_id),
        ).fetchone()
        if transfer is None:
            return None
        price_currency = transfer["price_currency"] or transfer["currency"]
        currency = "USD" if price_currency == "USC" else price_currency
        invoice_price = transfer["unit_price"]
        invoice_price_unit = transfer["price_unit"]
        invoice_price_currency = price_currency
        product = str(transfer["product"] or "").strip().lower()
        if product == "cotton" or "棉" in product:
            try:
                pricing_inputs = json.loads(transfer["pricing_inputs"] or "{}")
                exchange_rate = Decimal(str(transfer["fx_cny_per_usd"] or pricing_inputs["fx_cny_per_usd"]))
                if not exchange_rate.is_finite() or exchange_rate <= 0:
                    raise ValueError("Invalid exchange rate")
            except (KeyError, TypeError, ValueError, ArithmeticError, json.JSONDecodeError):
                if price_currency != "CNY":
                    raise TransferApprovalError(
                        "Receipt amount is missing or currency mismatch"
                    )
                exchange_rate = None
            unit_price = Decimal(transfer["unit_price"])
            if price_currency == "USC":
                cny_per_kg = (
                    unit_price / Decimal(100) * exchange_rate
                    / sale_manager.WEIGHT_IN_KG[transfer["price_unit"]]
                )
            elif price_currency == "USD":
                cny_per_kg = (
                    unit_price * exchange_rate
                    / sale_manager.WEIGHT_IN_KG[transfer["price_unit"]]
                )
            else:
                cny_per_kg = unit_price / sale_manager.WEIGHT_IN_KG[transfer["price_unit"]]
            invoice_price = format(
                cny_per_kg * sale_manager.WEIGHT_IN_KG["LB"], "f"
            )
            invoice_price_unit = "LB"
            invoice_price_currency = "CNY"
            currency = "CNY"
        current_amount = sale_manager._sale_total(
            invoice_price, invoice_price_unit,
            transfer["net_weight_kg"], "KG", invoice_price_currency,
        )
        receipts = connection.execute(
            """SELECT currency, SUM(amount) FROM receipts
               WHERE sale_id = ? AND user_id = ? GROUP BY currency""",
            (transfer["sale_id"], user_id),
        ).fetchall()
        receipt_amount = next(
            (Decimal(str(amount)) for receipt_currency, amount in receipts
             if receipt_currency == currency),
            None,
        )
        if receipt_amount is None or len(receipts) != 1:
            raise TransferApprovalError("Receipt amount is missing or currency mismatch")
        previous = connection.execute(
            """SELECT net_weight_kg FROM goods_transfers
               WHERE sale_id = ? AND user_id = ? AND approved = 1 AND id != ?""",
            (transfer["sale_id"], user_id, transfer_id),
        ).fetchall()
        previous_amount = sum((
            Decimal(sale_manager._sale_total(
                invoice_price, invoice_price_unit, weight, "KG",
                invoice_price_currency,
            ))
            for (weight,) in previous
        ), Decimal(0))
        if receipt_amount - previous_amount < Decimal(current_amount):
            raise TransferApprovalError("Receipt balance is insufficient")
        if commit:
            connection.execute(
                """UPDATE goods_transfers SET approved = 1, approved_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (transfer_id,),
            )
        return {
            "approved": True,
            "receipt_amount": format(receipt_amount, "f"),
            "transferred_amount": format(previous_amount, "f"),
            "current_amount": current_amount,
            "currency": currency,
        }
