from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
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
PRICE_TERMS = {
    "CIF": ("CIF {place}", "成本、保险费加运费（CIF）{place}"),
    "EXW_BONDED": ("EXW {place} BONDED WAREHOUSE", "仓库交货（EXW）{place}保税仓库"),
    "EXW_CLEARED": ("EXW {place} AFTER CLEARANCE", "仓库交货（EXW）{place}（清关后）"),
}
PRICE_TERM_FIELDS = ("price_term", "delivery_place", "delivery_place_zh")


def format_price_term(term, place, place_zh):
    if term is None and place is None and place_zh is None:
        return None, None
    if term not in PRICE_TERMS or not place or not place_zh:
        raise ValueError("Invalid sale price term")
    english, chinese = PRICE_TERMS[term]
    return english.format(place=place), chinese.format(place=place_zh)


class OrderNotFound(ValueError):
    pass


class SaleAllocationError(ValueError):
    pass


class SaleInventoryError(SaleAllocationError):
    pass


class SaleDeliveredError(SaleAllocationError):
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


def _positive_number(value, max_length=20):
    if len(value) > max_length or not re.fullmatch(r"\d+(?:\.\d{1,6})?", value):
        raise ValueError("Invalid amount")
    if Decimal(value) <= 0:
        raise ValueError("Amount must be positive")
    return value


def _waybill_net_weight_kg(value, unit):
    normalized_unit = WEIGHT_UNIT_ALIASES.get(str(unit or "").strip().upper())
    if normalized_unit is None or value in (None, ""):
        return None
    try:
        text = str(value).strip().replace(",", "")
        number = Decimal(text)
    except (InvalidOperation, ValueError) as error:
        raise SaleAllocationError("Invalid waybill net weight") from error
    if not number.is_finite() or number <= 0:
        raise SaleAllocationError("Invalid waybill net weight")
    return number * WEIGHT_IN_KG[normalized_unit]


def _sale_total(unit_price, price_unit, quantity, quantity_unit, price_currency=None):
    with localcontext() as context:
        context.prec = 100
        amount = (
            Decimal(unit_price) * Decimal(quantity)
            * WEIGHT_IN_KG[quantity_unit] / WEIGHT_IN_KG[price_unit]
        )
        if price_currency == "USC":
            amount /= Decimal(100)
        return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def list_sales(user_id, order_id=None):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        if order_id is not None and not connection.execute(
            "SELECT 1 FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
        ).fetchone():
            raise OrderNotFound("Order not found")
        connection.row_factory = sqlite3.Row
        where = "user_id = ?" + (" AND order_id = ?" if order_id is not None else "")
        parameters = (user_id, order_id) if order_id is not None else (user_id,)
        rows = connection.execute(
            f"""SELECT id, order_id, buyer_id, seller_id, buyer_name, buyer_address, seller_name, seller_address,
                      product, currency, price_unit, unit_price, quantity, quantity_unit,
                      price_currency, total_amount, delivery_date, created_at,
                      price_term, delivery_place, delivery_place_zh
                      , (SELECT short_name FROM suppliers WHERE suppliers.id = buyer_id) AS buyer_short_name
               FROM sales WHERE {where} ORDER BY id DESC""",
            parameters,
        ).fetchall()
        allocations = connection.execute(
            f"""SELECT sw.sale_id, sw.BL_NUMBER, sw.quantity, sw.quantity_unit
               FROM sale_waybills AS sw JOIN sales AS s ON s.id = sw.sale_id
               WHERE s.user_id = ? {"AND s.order_id = ?" if order_id is not None else ""}
               ORDER BY sw.rowid""",
            parameters,
        ).fetchall()
        transfers = connection.execute(
            f"""SELECT g.sale_id, g.BL_NUMBER, g.net_weight_kg
                FROM goods_transfers g JOIN sales s ON s.id = g.sale_id
                WHERE s.user_id = ? {"AND s.order_id = ?" if order_id is not None else ""}""",
            parameters,
        ).fetchall()
    by_sale = {}
    for allocation in allocations:
        by_sale.setdefault(allocation[0], []).append({
            "bl_number": allocation[1],
            "quantity": allocation[2],
            "quantity_unit": allocation[3],
        })
    delivered = {}
    for sale_id, number, weight in transfers:
        by_waybill = delivered.setdefault(sale_id, {})
        by_waybill[number] = by_waybill.get(number, Decimal(0)) + Decimal(weight)
    sales = []
    for row in rows:
        sale = dict(row)
        if sale["quantity_unit"] is None:
            sale["quantity_unit"] = sale["price_unit"]
        sale["price_currency"] = sale["price_currency"] or sale["currency"]
        sale["price_term_en"], sale["price_term_zh"] = format_price_term(
            *(sale[field] for field in PRICE_TERM_FIELDS)
        )
        if sale["total_amount"] is None:
            sale["total_amount"] = _sale_total(
                sale["unit_price"], sale["price_unit"], sale["quantity"], sale["quantity_unit"],
                sale["price_currency"],
            )
        sale["waybills"] = by_sale.get(sale["id"], [])
        by_waybill = delivered.get(sale["id"], {})
        sale["delivered_by_waybill_kg"] = {
            number: format(weight, "f") for number, weight in by_waybill.items()
        }
        sale["delivered_weight_kg"] = format(sum(by_waybill.values(), Decimal(0)), "f")
        sales.append(sale)
    return sales


def save_sale(user_id, order_id, fields, sale_id=None):
    required = {
        "buyer_id", "seller_id", "currency", "price_unit", "unit_price",
        "quantity", "delivery_date", "waybills",
    }
    if not required <= fields.keys() or fields.keys() - required - {
        "quantity_unit", "price_currency", *PRICE_TERM_FIELDS,
    }:
        raise ValueError("Invalid sale fields")
    supplied_terms = fields.keys() & set(PRICE_TERM_FIELDS)
    if supplied_terms and supplied_terms != set(PRICE_TERM_FIELDS):
        raise ValueError("Incomplete sale price term")
    if supplied_terms:
        term, place, place_zh = (fields[key].strip() for key in PRICE_TERM_FIELDS)
        if any(
            len(value) > 200 or any(char in "{}\r\n" or ord(char) < 32 for char in value)
            for value in (place, place_zh)
        ):
            raise ValueError("Invalid delivery place")
        format_price_term(term, place, place_zh)
        term_values = (term, place, place_zh)
    else:
        term_values = None
    buyer_id = _positive_id(fields["buyer_id"])
    seller_id = fields["seller_id"]
    if seller_id != "default":
        seller_id = _positive_id(seller_id)
    quantity_unit = fields.get("quantity_unit", fields["price_unit"])
    price_currency = fields.get("price_currency", fields["currency"])
    if (
        fields["currency"] not in {"CNY", "USD"}
        or fields["price_unit"] not in WEIGHT_IN_KG
        or quantity_unit not in WEIGHT_IN_KG
        or (price_currency != fields["currency"] and not (
            price_currency == "USC" and fields["currency"] == "USD"
            and fields["price_unit"] == "LB"
        ))
    ):
        raise ValueError("Invalid sale currency or unit")
    unit_price = _positive_number(fields["unit_price"], 22 if price_currency == "USC" else 20)
    quantity = _positive_number(fields["quantity"])
    allocations = fields["waybills"]
    if not isinstance(allocations, list) or not allocations:
        raise SaleAllocationError("At least one waybill is required")
    numbers = set()
    with localcontext() as context:
        context.prec = 100
        allocated_weight = Decimal(0)
        for item in allocations:
            if (
                not isinstance(item, dict)
                or item.keys() != {"bl_number", "quantity", "quantity_unit"}
                or any(not isinstance(value, str) for value in item.values())
                or not item["bl_number"].strip()
                or item["bl_number"] != item["bl_number"].strip()
                or item["bl_number"] in numbers
                or item["quantity_unit"] not in WEIGHT_IN_KG
            ):
                raise SaleAllocationError("Invalid waybill allocation")
            try:
                amount = _positive_number(item["quantity"])
            except ValueError as error:
                raise SaleAllocationError("Invalid waybill quantity") from error
            numbers.add(item["bl_number"])
            allocated_weight += Decimal(amount) * WEIGHT_IN_KG[item["quantity_unit"]]
        if allocated_weight != Decimal(quantity) * WEIGHT_IN_KG[quantity_unit]:
            raise SaleAllocationError("Waybill quantities do not match sale quantity")
    total_amount = _sale_total(unit_price, fields["price_unit"], quantity, quantity_unit, price_currency)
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
        connection.row_factory = sqlite3.Row
        previous = None
        if sale_id is not None:
            previous = connection.execute(
                "SELECT * FROM sales WHERE id = ? AND order_id = ? AND user_id = ?",
                (sale_id, order_id, user_id),
            ).fetchone()
            if previous is None:
                return None
            delivered_rows = connection.execute(
                "SELECT DISTINCT BL_NUMBER FROM goods_transfers WHERE sale_id = ?",
                (sale_id,),
            ).fetchall()
            if delivered_rows:
                if previous["buyer_id"] != buyer_id or previous["seller_id"] != str(seller_id):
                    raise SaleDeliveredError("Cannot change parties of a delivered sale")
                if any(row["BL_NUMBER"] not in numbers for row in delivered_rows):
                    raise SaleDeliveredError("Cannot remove a waybill with deliveries")
        for number in numbers:
            waybill = connection.execute(
                "SELECT BL_NET_WEIGHT, WEIGHT_UNIT FROM waybills WHERE BL_NUMBER = ? AND order_id = ?",
                (number, order_id),
            ).fetchone()
            if waybill is None:
                raise SaleAllocationError("Waybill does not belong to order")
            available_weight, stock_unit = waybill
            total_stock = _waybill_net_weight_kg(available_weight, stock_unit)
            if total_stock is not None:
                allocated_stock = connection.execute(
                    """SELECT sw.quantity, sw.quantity_unit
                       FROM sale_waybills AS sw JOIN sales AS s ON s.id = sw.sale_id
                       WHERE sw.BL_NUMBER = ? AND s.order_id = ? AND s.user_id = ?
                         AND s.id != COALESCE(?, -1)""",
                    (number, order_id, user_id, sale_id),
                ).fetchall()
                sold_weight = sum(
                    (Decimal(str(amount)) * WEIGHT_IN_KG[unit]
                     for amount, unit in allocated_stock),
                    Decimal(0),
                )
                requested = next(
                    item for item in allocations if item["bl_number"] == number
                )
                requested_weight = (
                    Decimal(requested["quantity"])
                    * WEIGHT_IN_KG[requested["quantity_unit"]]
                )
                if total_stock - sold_weight < requested_weight:
                    raise SaleInventoryError("Waybill inventory is insufficient")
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
        if previous is not None and previous["buyer_id"] == buyer_id:
            buyer = (previous["buyer_name"], previous["buyer_address"])
        if previous is not None and previous["seller_id"] == str(seller_id):
            seller = (
                previous["seller_name"], previous["seller_address"],
                previous["seller_foreign_bank_account"], previous["seller_cny_bank_account"],
            )
        if buyer is None or seller is None or not seller[0] or not seller[1]:
            raise ValueError("Invalid buyer or seller")
        values = (
            buyer_id, *seller, *buyer, order[0], fields["currency"],
            fields["price_unit"], unit_price, quantity, quantity_unit,
            total_amount, fields["delivery_date"], price_currency, str(seller_id),
        )
        if term_values is None:
            term_values = (
                tuple(previous[key] for key in PRICE_TERM_FIELDS)
                if previous is not None else (None, None, None)
            )
        values += term_values
        if previous is None:
            cursor = connection.execute(
                """INSERT INTO sales
               (order_id, user_id, buyer_id, seller_name, seller_address,
                seller_foreign_bank_account, seller_cny_bank_account, buyer_name,
                buyer_address, product, currency, price_unit, unit_price, quantity,
                quantity_unit, total_amount, delivery_date, price_currency, seller_id,
                price_term, delivery_place, delivery_place_zh)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (order_id, user_id, *values),
            )
            sale_id = cursor.lastrowid
        else:
            connection.execute(
                """UPDATE sales SET buyer_id = ?, seller_name = ?, seller_address = ?,
                   seller_foreign_bank_account = ?, seller_cny_bank_account = ?, buyer_name = ?,
                   buyer_address = ?, product = ?, currency = ?, price_unit = ?, unit_price = ?,
                   quantity = ?, quantity_unit = ?, total_amount = ?, delivery_date = ?,
                   price_currency = ?, seller_id = ?, price_term = ?, delivery_place = ?,
                   delivery_place_zh = ? WHERE id = ? AND order_id = ? AND user_id = ?""",
                (*values, sale_id, order_id, user_id),
            )
            connection.execute("DELETE FROM sale_waybills WHERE sale_id = ?", (sale_id,))
        connection.executemany(
            """INSERT INTO sale_waybills (sale_id, BL_NUMBER, quantity, quantity_unit)
               VALUES (?, ?, ?, ?)""",
            ((sale_id, item["bl_number"], item["quantity"], item["quantity_unit"])
             for item in allocations),
        )
        return sale_id


def create_sale(user_id, order_id, fields):
    return save_sale(user_id, order_id, fields)


def delete_sale(user_id, order_id, sale_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        exists = connection.execute(
            "SELECT 1 FROM sales WHERE id = ? AND order_id = ? AND user_id = ?",
            (sale_id, order_id, user_id),
        ).fetchone()
        if not exists:
            return 0
        db_manager.delete_goods_transfers(connection, user_id, order_id, sale_id=sale_id)
        connection.execute("DELETE FROM sale_waybills WHERE sale_id = ?", (sale_id,))
        connection.execute(
            "DELETE FROM sales WHERE id = ? AND order_id = ? AND user_id = ?",
            (sale_id, order_id, user_id),
        )
        return 1