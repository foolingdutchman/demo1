from contextlib import closing
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re
import sqlite3

import db_manager


PROFILE_FIELDS = (
    "company_name", "company_address", "foreign_bank_account", "cny_bank_account",
)
PROFILE_OPTIONAL_FIELDS = ("company_name_zh", "company_address_zh")
WEIGHT_IN_KG = {
    "MT": Decimal("1000"),
    "KG": Decimal("1"),
    "LB": Decimal("0.45359237"),
}


class OrderNotFound(ValueError):
    pass


def _validate_profile(fields):
    if not set(PROFILE_FIELDS) <= fields.keys() or fields.keys() - set(
        PROFILE_FIELDS + PROFILE_OPTIONAL_FIELDS
    ) or any(
        len(value) > 2000 for value in fields.values()
    ):
        raise ValueError("Invalid company profile")
    values = {key: value.strip() for key, value in fields.items()}
    if not values["company_name"] or not values["company_address"]:
        raise ValueError("Company name and address are required")
    return values


def list_profiles(user_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        default = connection.execute(
            """SELECT company_name, company_address, foreign_bank_account, cny_bank_account,
                      company_name_zh, company_address_zh
               FROM users WHERE id = ?""", (user_id,),
        ).fetchone()
        rows = connection.execute(
            """SELECT id, company_name, company_address, foreign_bank_account, cny_bank_account,
                      company_name_zh, company_address_zh
               FROM company_profiles WHERE user_id = ? ORDER BY id""", (user_id,),
        ).fetchall()
    profiles = []
    if default is not None:
        profiles.append({"id": "default", **dict(zip(PROFILE_FIELDS + PROFILE_OPTIONAL_FIELDS, default))})
    profiles.extend(
        {"id": str(row[0]), **dict(zip(PROFILE_FIELDS + PROFILE_OPTIONAL_FIELDS, row[1:]))} for row in rows
    )
    return profiles


def save_profile(user_id, fields, profile_id=None):
    values = _validate_profile(fields)
    columns = PROFILE_FIELDS + tuple(key for key in PROFILE_OPTIONAL_FIELDS if key in values)
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        if profile_id is None:
            cursor = connection.execute(
                f"INSERT INTO company_profiles (user_id, {', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in range(len(columns) + 1))})",
                (user_id, *(values[key] for key in columns)),
            )
            return cursor.lastrowid
        cursor = connection.execute(
            f"UPDATE company_profiles SET {', '.join(f'{key} = ?' for key in columns)} "
            "WHERE id = ? AND user_id = ?",
            (*(values[key] for key in columns), profile_id, user_id),
        )
        return profile_id if cursor.rowcount else None


def _positive_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2 ** 63:
        raise ValueError("Invalid identifier")
    return int(value)


def _positive_number(value):
    if len(value) > 20 or not re.fullmatch(r"\d+(?:\.\d{1,6})?", value):
        raise ValueError("Invalid amount")
    if Decimal(value) <= 0:
        raise ValueError("Amount must be positive")
    return value


def _sale_total(unit_price, price_unit, quantity, quantity_unit):
    with localcontext() as context:
        context.prec = 100
        amount = (
            Decimal(unit_price) * Decimal(quantity)
            * WEIGHT_IN_KG[quantity_unit] / WEIGHT_IN_KG[price_unit]
        )
        return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def list_sales(user_id, order_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        if not connection.execute(
            "SELECT 1 FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
        ).fetchone():
            raise OrderNotFound("Order not found")
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT id, order_id, buyer_name, buyer_address, seller_name, seller_address,
                      product, currency, price_unit, unit_price, quantity, quantity_unit,
                      total_amount, delivery_date, created_at
               FROM sales WHERE order_id = ? AND user_id = ? ORDER BY id DESC""",
            (order_id, user_id),
        ).fetchall()
    sales = []
    for row in rows:
        sale = dict(row)
        if sale["quantity_unit"] is None:
            sale["quantity_unit"] = sale["price_unit"]
        if sale["total_amount"] is None:
            sale["total_amount"] = _sale_total(
                sale["unit_price"], sale["price_unit"], sale["quantity"], sale["quantity_unit"]
            )
        sales.append(sale)
    return sales


def create_sale(user_id, order_id, fields):
    required = {
        "buyer_id", "seller_id", "currency", "price_unit", "unit_price",
        "quantity", "delivery_date",
    }
    if not required <= fields.keys() or fields.keys() - required - {"quantity_unit"}:
        raise ValueError("Invalid sale fields")
    buyer_id = _positive_id(fields["buyer_id"])
    seller_id = fields["seller_id"]
    if seller_id != "default":
        seller_id = _positive_id(seller_id)
    quantity_unit = fields.get("quantity_unit", fields["price_unit"])
    if (
        fields["currency"] not in {"CNY", "USD"}
        or fields["price_unit"] not in WEIGHT_IN_KG
        or quantity_unit not in WEIGHT_IN_KG
    ):
        raise ValueError("Invalid sale currency or unit")
    unit_price = _positive_number(fields["unit_price"])
    quantity = _positive_number(fields["quantity"])
    total_amount = _sale_total(unit_price, fields["price_unit"], quantity, quantity_unit)
    try:
        if date.fromisoformat(fields["delivery_date"]).isoformat() != fields["delivery_date"]:
            raise ValueError("Invalid delivery date")
    except ValueError as error:
        raise ValueError("Invalid delivery date") from error
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        order = connection.execute(
            "SELECT product FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone()
        if order is None:
            raise OrderNotFound("Order not found")
        buyer = connection.execute(
            "SELECT company_name, company_address FROM suppliers WHERE id = ? AND user_id = ?",
            (buyer_id, user_id),
        ).fetchone()
        if seller_id == "default":
            seller = connection.execute(
                """SELECT company_name, company_address, foreign_bank_account, cny_bank_account
                   FROM users WHERE id = ?""", (user_id,),
            ).fetchone()
        else:
            seller = connection.execute(
                """SELECT company_name, company_address, foreign_bank_account, cny_bank_account
                   FROM company_profiles WHERE id = ? AND user_id = ?""",
                (seller_id, user_id),
            ).fetchone()
        if buyer is None or seller is None or not seller[0] or not seller[1]:
            raise ValueError("Invalid buyer or seller")
        cursor = connection.execute(
            """INSERT INTO sales
               (order_id, user_id, buyer_id, seller_name, seller_address,
                seller_foreign_bank_account, seller_cny_bank_account, buyer_name,
                buyer_address, product, currency, price_unit, unit_price, quantity,
                quantity_unit, total_amount, delivery_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (order_id, user_id, buyer_id, *seller, *buyer, order[0],
             fields["currency"], fields["price_unit"], unit_price, quantity, quantity_unit,
             total_amount, fields["delivery_date"]),
        )
        return cursor.lastrowid