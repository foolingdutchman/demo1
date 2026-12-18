from contextlib import closing
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import json
from pathlib import Path
import re
import sqlite3

import db_manager
from business_managers import goods_transfer
from business_managers import sale_manager
from business_managers.contract_maker import domestic_sale_contract, import_invoice
from business_managers.contract_maker.purchase_contract import _contract_abbreviation, _contract_date_code


TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates"


class SaleInvoiceError(ValueError):
    pass


class SaleInvoiceTemplateError(ValueError):
    pass


def _render_template(filename, values):
    try:
        template = (TEMPLATE_DIR / filename).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SaleInvoiceTemplateError("Sales invoice template is unavailable") from error

    def replace(match):
        key = match.group(1)
        if key not in values:
            raise SaleInvoiceTemplateError(f"Unknown template field: {key}")
        return str(values[key])

    rendered = re.sub(r"\{\s*([A-Za-z_][A-Za-z_0-9]*)\s*\}", replace, template)
    if re.search(r"\{[^{}]*\}", rendered):
        raise SaleInvoiceTemplateError("Unresolved sales invoice template field")
    return rendered


def _weight(value, unit):
    try:
        result = sale_manager._waybill_net_weight_kg(value, unit)
    except sale_manager.SaleAllocationError as error:
        raise SaleInvoiceError("Invalid weight") from error
    if result is None:
        raise SaleInvoiceError("Missing weight or unit")
    return result


def _text(value):
    return str(value or "").strip() or "—"


def _mapping(value):
    if value in (None, ""):
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise SaleInvoiceError("Invalid order pricing inputs") from error
    if not isinstance(value, dict):
        raise SaleInvoiceError("Invalid order pricing inputs")
    return value


def _render_documents(sale, order, waybill, receipt, selected, invoice_no, invoice_date):
    unit = receipt.get("weight_unit")
    selected_numbers = {item["container_number"].strip() for item in selected}
    all_containers = receipt["containers"]
    full = len(selected) == len(all_containers)
    try:
        package_counts = [
            int(goods_transfer._packages(item.get("package_count")))
            for item in all_containers
        ]
    except goods_transfer.TransferError as error:
        raise SaleInvoiceError("Invalid package count") from error
    total_packages = sum(package_counts)
    entries = [{
        "number": waybill["BL_NUMBER"],
        "net": receipt.get("total_net_weight"),
        "gross": receipt.get("total_gross_weight"),
        "packages": total_packages,
    }] if full else [{
        "number": str(item["container_number"]).strip(),
        "net": item.get("net_weight"),
        "gross": item.get("gross_weight"),
        "packages": packages,
    } for item, packages in zip(all_containers, package_counts)
        if str(item["container_number"]).strip() in selected_numbers]
    rows = []
    for item in entries:
        net = _weight(item["net"], unit)
        gross = _weight(item["gross"], unit)
        if gross < net:
            raise SaleInvoiceError("Gross weight is less than net weight")
        rows.append((item["number"], item["packages"], net, gross))
    payable = sum((row[2] for row in rows), Decimal(0))
    waybill_net = _weight(waybill["BL_NET_WEIGHT"], waybill["WEIGHT_UNIT"])
    with localcontext() as context:
        context.prec = 100
        allocated_weights = [waybill_net] if full else [
            (waybill_net * row[1] / total_packages).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            for row in rows
        ]
    if not allocated_weights or any(weight <= 0 for weight in allocated_weights):
        raise SaleInvoiceError("Waybill weight is too small to allocate")
    net = sum(allocated_weights, Decimal(0))
    price_currency = sale["price_currency"] or sale["currency"]
    if price_currency not in {"USD", "CNY", "USC"} or sale["price_unit"] not in sale_manager.WEIGHT_IN_KG:
        raise SaleInvoiceError("Invalid sale price unit or currency")
    product_type = domestic_sale_contract._product_type(sale, order)
    invoice_price = sale["unit_price"]
    invoice_price_unit = sale["price_unit"]
    invoice_currency = price_currency
    amount_currency = "USD" if price_currency == "USC" else price_currency
    if product_type == "cotton":
        pricing_inputs = _mapping(order.get("pricing_inputs"))
        sales_profit_inputs = _mapping(order.get("sales_profit_inputs"))
        exchange_rate = None
        if price_currency != "CNY":
            try:
                exchange_rate = Decimal(str(
                    sale.get("fx_cny_per_usd")
                    or sales_profit_inputs.get("fx_cny_per_usd")
                    or pricing_inputs["fx_cny_per_usd"]
                ))
            except (KeyError, ArithmeticError, TypeError, ValueError):
                raise SaleInvoiceError(
                    "Exchange rate is required for cotton sales invoice"
                ) from None
            if not exchange_rate.is_finite() or exchange_rate <= 0:
                raise SaleInvoiceError("Invalid exchange rate")
        unit_price = Decimal(sale["unit_price"])
        if price_currency == "USC":
            cny_per_kg = unit_price / Decimal(100) * exchange_rate / sale_manager.WEIGHT_IN_KG[sale["price_unit"]]
        elif price_currency == "USD":
            cny_per_kg = unit_price * exchange_rate / sale_manager.WEIGHT_IN_KG[sale["price_unit"]]
        else:
            cny_per_kg = unit_price / sale_manager.WEIGHT_IN_KG[sale["price_unit"]]
        invoice_price = format(
            (cny_per_kg * sale_manager.WEIGHT_IN_KG["LB"]).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            ),
            "f",
        )
        invoice_price_unit = "LB"
        invoice_currency = "CNY"
        amount_currency = "CNY"
    try:
        total_amount = sale_manager._sale_total(
            invoice_price, invoice_price_unit, net, "KG", invoice_currency
        )
        payable_amount = sale_manager._sale_total(
            invoice_price, invoice_price_unit, payable, "KG", invoice_currency
        )
        price_term, _ = sale_manager.format_price_term(
            sale["price_term"], sale["delivery_place"], sale["delivery_place_zh"]
        )
    except (ValueError, ArithmeticError) as error:
        raise SaleInvoiceError("Invalid sale price") from error
    contract_no = (
        f"SC-{_contract_abbreviation(product_type)}-"
        f"{_contract_abbreviation(sale.get('buyer_short_name') or sale['buyer_name'])}-"
        f"{_contract_date_code(sale['created_at'])}"
    )
    product = _text(sale.get("product") or order.get("product") or order.get("source_quotation_product"))
    package_unit = _text(waybill["PACK_UNIT"] or order.get("package_unit"))
    values = {
        "date": invoice_date, "invoice_date": invoice_date, "invoice_no": invoice_no,
        "seller": _text(sale["seller_name"]), "seller_address": _text(sale["seller_address"]),
        "buyer_name": _text(sale["buyer_name"]), "buyer": _text(sale["buyer_name"]),
        "buyer_address": _text(sale["buyer_address"]), "contract_no": contract_no,
        "bl_no": waybill["BL_NUMBER"], "port_of_loading": _text(waybill["PORT_OF_LOADING"]),
        "port_of_load": _text(waybill["PORT_OF_LOADING"]),
        "port_of_discharge": _text(waybill["PORT_OF_DISCHARGE"]),
        "vessel_voyage_no": _text(waybill["VOYAGE_NUMBER"]),
        "product": product, "commodity": product,
        "price_unit": f"{invoice_currency}/{invoice_price_unit}",
        "price_currency": amount_currency,
        "price": _text(invoice_price), "net_weight": goods_transfer._format_number(net),
        "total_amount": f"{Decimal(total_amount):,.2f}",
        "payable_weight": goods_transfer._format_number(payable),
        "payable_amount": f"{Decimal(payable_amount):,.2f}",
        "crop_year": _text(order.get("crop_year")), "staple_length": _text(order.get("length_mm")),
        "mic": _text(order.get("micronaire")),
        "strength": _text(order.get("strength_min") or order.get("strength_average")),
        "pack_number": sum(row[1] for row in rows), "package_unit": package_unit,
        "price_term": _text(price_term),
    }
    invoice = _render_template("domestic_sale_cotton_invoice.md", values)
    if product_type != "cotton":
        invoice = invoice.replace("AFRICAN RAW COTTON,", product + ",")
        invoice = re.sub(r"(?m)^\s*\|\s*(?:GRADE:|STAPLE:|MIC:|STRENGTH:).*\n?", "", invoice)
        invoice = invoice.replace("TOTAL BALES:", f"TOTAL {package_unit}:")
        invoice = invoice.replace("BALES ONLY", f"{package_unit} ONLY")
    packing_values = {
        **values,
        "total_net_weight": goods_transfer._format_number(net),
        "total_gross_weight": goods_transfer._format_number(sum((row[3] for row in rows), Decimal(0))),
    }
    try:
        packing_template = (TEMPLATE_DIR / "domestic_sale_packinglist_template.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SaleInvoiceTemplateError("Packing list template is unavailable") from error
    heading = "{select_all_conainer?**B/L No.**:**Container No.** }"
    row_marker = "{select_all_conainer?bl_no:container_no}"
    if heading not in packing_template or row_marker not in packing_template:
        raise SaleInvoiceTemplateError("Invalid packing list template")
    packing_template = packing_template.replace(heading, "**B/L No.**" if full else "**Container No.**")
    row_pattern = re.compile(r"(?m)^" + re.escape(row_marker) + r".*$")
    row_text = "\n".join(
        f"{number}\t{packages}\t{goods_transfer._format_number(allocated_net)}"
        f"\t{goods_transfer._format_number(gross)}"
        for (number, packages, _row_net, gross), allocated_net in zip(rows, allocated_weights)
    )
    if len(rows) > 1:
        row_text += (
            f"\nTOTAL\t{sum(row[1] for row in rows)}\t{goods_transfer._format_number(net)}"
            f"\t{goods_transfer._format_number(sum((row[3] for row in rows), Decimal(0)))}"
        )
    packing_template = row_pattern.sub(lambda _: row_text, packing_template)

    def replace_packing(match):
        key = match.group(1)
        if key not in packing_values:
            raise SaleInvoiceTemplateError(f"Unknown packing list field: {key}")
        return str(packing_values[key])

    packing = re.sub(r"\{\s*([A-Za-z_][A-Za-z_0-9]*)\s*\}", replace_packing, packing_template)
    if re.search(r"\{[^{}]*\}", packing):
        raise SaleInvoiceTemplateError("Unresolved packing list template field")
    try:
        invoice_pdf = import_invoice.build_document_pdf(invoice, "Sales Invoice", table_borders=False)
        packing_pdf = import_invoice.build_document_pdf(packing, "Packing List")
    except import_invoice.InvoiceGenerationError as error:
        raise SaleInvoiceTemplateError("Could not render sales documents") from error
    return invoice_pdf, packing_pdf, goods_transfer._format_number(payable), payable_amount, values["price_currency"]


def create_invoice(user_id, order_id, number, fields):
    if fields.keys() != {"sale_id", "containers"}:
        raise SaleInvoiceError("Invalid invoice fields")
    try:
        sale_id = sale_manager._positive_id(fields["sale_id"])
    except (ValueError, TypeError) as error:
        raise SaleInvoiceError("Invalid sale") from error
    containers = fields["containers"]
    if (not isinstance(containers, list) or not containers or any(
        not isinstance(item, dict) or item.keys() != {"container_number"}
        or not isinstance(item["container_number"], str) for item in containers
    )):
        raise SaleInvoiceError("Invalid containers")
    numbers = [item["container_number"].strip() for item in containers]
    if not all(numbers) or len(numbers) != len(set(numbers)):
        raise SaleInvoiceError("Invalid containers")
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.row_factory = sqlite3.Row
        order = connection.execute(
            "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
        ).fetchone()
        waybill = connection.execute(
            "SELECT * FROM waybills WHERE BL_NUMBER = ? AND order_id = ?", (number, order_id)
        ).fetchone()
        sale = connection.execute(
            """SELECT s.*, b.short_name AS buyer_short_name FROM sales s
               JOIN sale_waybills sw ON sw.sale_id = s.id
               LEFT JOIN suppliers b ON b.id = s.buyer_id
               WHERE s.id = ? AND s.user_id = ? AND sw.BL_NUMBER = ?
                 AND ? IN (
                     SELECT linked.order_id FROM sale_orders linked WHERE linked.sale_id = s.id
                     UNION ALL SELECT s.order_id WHERE NOT EXISTS (
                         SELECT 1 FROM sale_orders missing WHERE missing.sale_id = s.id
                     )
                 )""",
            (sale_id, user_id, number, order_id),
        ).fetchone()
        if order is None or waybill is None or sale is None or not waybill["WAREHOUSE_RECEIPT_JSON"]:
            raise SaleInvoiceError("Waybill, warehouse receipt or sale allocation not found")
        receipt = json.loads(waybill["WAREHOUSE_RECEIPT_JSON"])
        if not isinstance(receipt, dict) or not isinstance(receipt.get("containers"), list):
            raise SaleInvoiceError("Invalid warehouse receipt")
        items = receipt["containers"]
        if not items or any(not isinstance(item, dict) for item in items):
            raise SaleInvoiceError("Invalid warehouse receipt")
        available = [str(item.get("container_number") or "").strip() for item in items]
        if not all(available) or len(available) != len(set(available)) or not set(numbers).issubset(available):
            raise SaleInvoiceError("Invalid warehouse container numbers")
        existing = {row[0] for row in connection.execute(
            "SELECT container_number FROM sale_invoice_containers WHERE order_id = ? AND BL_NUMBER = ?",
            (order_id, number),
        )}
        if existing.intersection(numbers):
            raise SaleInvoiceError("Container already invoiced")
        sale = dict(sale)
        order = dict(order)
        product = domestic_sale_contract._product_type(sale, order)
        today = date.today().isoformat()
        prefix = (
            f"INV-{_contract_abbreviation(product)}-"
            f"{_contract_abbreviation(sale['buyer_short_name'] or sale['buyer_name'])}-"
            f"{_contract_date_code(today)}"
        )
        sequence = connection.execute(
            "SELECT next_number FROM sale_invoice_sequences WHERE prefix = ?", (prefix,)
        ).fetchone()
        next_number = sequence[0] if sequence else 1
        invoice_no = f"{prefix}-{next_number:03d}"
        invoice_pdf, packing_pdf, weight, amount, currency = _render_documents(
            sale, order, dict(waybill), receipt, containers, invoice_no, today
        )
        connection.execute(
            """INSERT INTO sale_invoice_sequences (prefix, next_number) VALUES (?, ?)
               ON CONFLICT(prefix) DO UPDATE SET next_number = excluded.next_number""",
            (prefix, next_number + 1),
        )
        cursor = connection.execute(
            """INSERT INTO sale_invoices
               (order_id, user_id, sale_id, buyer_name, BL_NUMBER, invoice_no, payable_weight_kg,
                payable_amount, currency, invoice_pdf, packing_pdf)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (order_id, user_id, sale_id, sale["buyer_name"], number, invoice_no, weight,
             amount, currency, sqlite3.Binary(invoice_pdf), sqlite3.Binary(packing_pdf)),
        )
        connection.executemany(
            """INSERT INTO sale_invoice_containers (invoice_id, order_id, BL_NUMBER, container_number)
               VALUES (?, ?, ?, ?)""",
            ((cursor.lastrowid, order_id, number, item) for item in numbers),
        )
        return cursor.lastrowid
