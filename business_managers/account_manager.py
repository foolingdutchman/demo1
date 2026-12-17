from decimal import Decimal
import json
import db_manager
from business_managers import sale_manager
import sqlite3
DatabaseError = sqlite3.Error
WEIGHT_IN_KG = {
    "MT": Decimal("1000"),
    "KG": Decimal("1"),
    "LB": Decimal("0.45359237"),
}
WEIGHT_UNIT_ALIASES = {
    "KG": "KG",
    "KGS": "KG",
    "KILOGRAM": "KG",
    "KILOGRAMS": "KG",
    "MT": "MT",
    "TON": "MT",
    "TONS": "MT",
    "T": "MT",
    "LB": "LB",
    "LBS": "LB",
}
def amount_in_cny(amount, currency, cny_rate):
    if currency == "CNY":
        return amount
    if cny_rate is None:
        raise ValueError("CNY rate is required for conversion")
    if currency == "USC":
        return amount * cny_rate / 100
    return amount * cny_rate


def _record_value(record, key, index):
    return record[key] if hasattr(record, "keys") else record[index]


def payment_amount_in_cny(payment, cny_rate):
    amount = Decimal(str(_record_value(payment, "amount", 6)))
    currency = _record_value(payment, "currency", 7)
    if currency == "CNY":
        return amount
    exchange_rate = _record_value(payment, "exchange_rate", 8)
    if currency != "USD" and exchange_rate is not None:
        rate = Decimal(str(exchange_rate))
        if not rate.is_finite() or rate <= 0:
            raise ValueError("Payment exchange rate must be positive")
        if cny_rate is None:
            raise ValueError("CNY rate is required for conversion")
        return amount / rate * cny_rate
    return amount_in_cny(amount, currency, cny_rate)


def _add_summary_metric(groups, product, stage, quantity_tons, amount_cny):
    product = str(product or "—").strip()
    key = product.casefold()
    summary = groups.setdefault(key, {"product": product})
    quantity_key = f"{stage}_quantity_tons"
    amount_key = f"{stage}_amount_cny"
    summary[quantity_key] = summary.get(quantity_key, Decimal("0")) + quantity_tons
    summary[amount_key] = summary.get(amount_key, Decimal("0")) + amount_cny


def _format_summary(groups):
    return [
        {
            key: (
                f"{value:,.3f}" if key.endswith("_quantity_tons")
                else f"{value:,.2f}" if key.endswith("_amount_cny")
                else value
            )
            for key, value in summary.items()
        }
        for _, summary in sorted(groups.items())
    ]


def _weight_in_tons(value, unit):
    weight_kg = sale_manager._weight_kg(
        value, unit, sale_manager.PROGRESS_WEIGHT_UNITS
    )
    return weight_kg / Decimal("1000") if weight_kg is not None else None


def _sale_amount_for_weight(sale, weight_kg, cny_rate):
    quantity_kg = sale_manager._weight_kg(
        sale.get("quantity"),
        sale.get("quantity_unit") or sale.get("price_unit"),
        sale_manager.PROGRESS_WEIGHT_UNITS,
    )
    if quantity_kg is None or quantity_kg <= 0:
        return Decimal("0")
    total_amount_cny = amount_in_cny(
        Decimal(str(sale["total_amount"])), sale["currency"], cny_rate
    )
    return total_amount_cny * weight_kg / quantity_kg


def list_accounts(user_id):
    recent_price = db_manager.get_recent_marketing_price("usd_cny")
    cny_rate = Decimal(str(recent_price["price"])) if recent_price else None
    orders = db_manager.list_orders(user_id)
    sales = sale_manager.list_sales(user_id)
    waybills = db_manager.list_waybills(user_id)
    receipts = db_manager.list_receipts(user_id)
    payments = db_manager.list_payments(user_id)
    contract_amount = Decimal("0")
    sales_amount = Decimal("0")
    paid_amount = Decimal("0")
    received_amount = Decimal("0")
    for order in orders:
        contract_amount += amount_in_cny(
            Decimal(str(order["total_amount_usd"])), "USD", cny_rate
        )
    for sale in sales:
        sales_amount += amount_in_cny(
            Decimal(str(sale["total_amount"])), sale["currency"], cny_rate
        )
    for payment in payments:
        paid_amount += payment_amount_in_cny(payment, cny_rate)
    for receipt in receipts:
        received_amount += amount_in_cny(
            Decimal(str(_record_value(receipt, "amount", 6))),
            _record_value(receipt, "currency", 7),
            cny_rate,
        )
    inventory_summary = {}
    orders_by_id = {order["id"]: order for order in orders}
    for order in orders:
        quantity_tons = Decimal(str(order.get("quantity_tons") or "0"))
        amount_cny = amount_in_cny(
            Decimal(str(order["total_amount_usd"])), "USD", cny_rate
        )
        product = order.get("product") or order.get("product_type")
        _add_summary_metric(
            inventory_summary, product, "order",
            quantity_tons, amount_cny,
        )
    for waybill in waybills:
        order = orders_by_id.get(waybill["order_id"])
        if order is None:
            continue
        product = order.get("product") or order.get("product_type")
        quantity_tons = _weight_in_tons(
            waybill.get("BL_NET_WEIGHT"), waybill.get("WEIGHT_UNIT")
        )
        if quantity_tons is not None:
            price = Decimal(str(order.get("supplier_price_usd_per_ton") or "0"))
            amount_cny = amount_in_cny(price * quantity_tons, "USD", cny_rate)
            _add_summary_metric(
                inventory_summary, product, "waybill",
                quantity_tons, amount_cny,
            )
        receipt = waybill.get("warehouse_receipt") or {}
        warehouse_quantity_tons = _weight_in_tons(
            receipt.get("total_net_weight"), receipt.get("weight_unit")
        )
        if warehouse_quantity_tons is not None:
            price = Decimal(str(order.get("supplier_price_usd_per_ton") or "0"))
            amount_cny = amount_in_cny(
                price * warehouse_quantity_tons, "USD", cny_rate
            )
            _add_summary_metric(
                inventory_summary, product, "warehouse",
                warehouse_quantity_tons, amount_cny,
            )

    sales_summary = {}
    for sale in sales:
        product = sale.get("product")
        quantity_tons = _weight_in_tons(
            sale.get("quantity"), sale.get("quantity_unit") or sale.get("price_unit")
        )
        amount_cny = amount_in_cny(
            Decimal(str(sale["total_amount"])), sale["currency"], cny_rate
        )
        _add_summary_metric(
            sales_summary, product, "sales",
            quantity_tons or Decimal("0"), amount_cny,
        )
        quantity_by_waybill_kg = Decimal("0")
        for allocation in sale.get("waybills") or []:
            allocation_kg = sale_manager._weight_kg(
                allocation.get("quantity"), allocation.get("quantity_unit"),
                sale_manager.PROGRESS_WEIGHT_UNITS,
            )
            if allocation_kg is not None:
                quantity_by_waybill_kg += allocation_kg
        waybill_quantity_tons = quantity_by_waybill_kg / Decimal("1000")
        _add_summary_metric(
            sales_summary, product, "fulfilled",
            waybill_quantity_tons,
            _sale_amount_for_weight(sale, quantity_by_waybill_kg, cny_rate),
        )
        delivered_weight_kg = Decimal(
            str(sale.get("verified_delivered_weight_kg") or "0")
        )
        if not delivered_weight_kg.is_finite() or delivered_weight_kg < 0:
            delivered_weight_kg = Decimal("0")
        _add_summary_metric(
            sales_summary, product, "delivered",
            delivered_weight_kg / Decimal("1000"),
            _sale_amount_for_weight(sale, delivered_weight_kg, cny_rate),
        )
    receiveable_currency = "CNY"
    payable_currency = "CNY"

    return  [{
        "payable_amount": f"{contract_amount - paid_amount:,.2f}",
        "receivable_amount": f"{sales_amount - received_amount:,.2f}",
        "paid_amount": f"{paid_amount:,.2f}",
        "received_amount": f"{received_amount:,.2f}",
        "inventory_summary": _format_summary(inventory_summary),
        "sales_summary": _format_summary(sales_summary),
        "orders": orders,
        "sales": sales,
        "receipts": receipts,
        "payments": payments,
        "receiveable_currency": receiveable_currency,
        "payable_currency": payable_currency
    }]

