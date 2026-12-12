from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
import math
import db_manager
import sale_manager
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
        return amount * cny_rate/100
    return amount * cny_rate


def list_accounts(user_id):
    cny_rate = db_manager.get_recent_marketing_price("usd_cny")["price"] if db_manager.get_recent_marketing_price("usd_cny") else None
    orders = db_manager.list_orders(user_id)
    sales = sale_manager.list_sales(user_id)
    receipts = db_manager.list_receipts(user_id)
    payments = db_manager.list_payments(user_id)
    payable_amount=0
    receivable_amount=0
    for order in orders:
       payable_amount +=amount_in_cny(float(order["total_amount_usd"]) , "USD", cny_rate)
    for sale in sales:
        receivable_amount +=amount_in_cny(float(sale["total_amount"]), sale["currency"], cny_rate)
    receiveable_currency = "CNY"
    payable_currency = "CNY"

    return  [{
        "payable_amount": f"{payable_amount:,.2f}",
        "receivable_amount": f"{receivable_amount:,.2f}",
        "orders": orders,
        "sales": sales,
        "receipts": receipts,
        "payments": payments,
        "receiveable_currency": receiveable_currency,
        "payable_currency": payable_currency
    }]
      

