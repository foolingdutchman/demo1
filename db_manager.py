from contextlib import closing
from decimal import Decimal, InvalidOperation
from email import policy
from email.parser import HeaderParser
from pathlib import Path
import json
import hashlib
import logging
import secrets
import sqlite3

from openpyxl import load_workbook

import docs_analysis.excel_analysis as excel_analysis
import docs_analysis.pdf_analysis as pdf_analysis
from docs_analysis.vision_analysis import FIELD_VALIDATORS
from business_managers import quotation_manager


DATABASE_PATH = Path(__file__).with_name("uploads.db")
COTTON_QUOTATION_PATH = Path(__file__).with_name("quotations.xlsx")
DatabaseError = sqlite3.Error
PRODUCT_PRICE_TABLES = {
    "cc_index_3128b": "cc_index_3128b_daily_prices",
    "cc_index_2227b": "cc_index_2227b_daily_prices",
    "cc_index_2129b": "cc_index_2129b_daily_prices",
    "sesame": "sesame_daily_prices",
    "peanut": "peanut_daily_prices",
    "peanut_meal": "peanut_meal_daily_prices",
}

MARKETING_PRICE_TABLE = {
    "btc": "btc_instance_price",
    "eth": "eth_instance_price",
    "usd_cny": "usd_cny_instance_price",
    "gold": "gold_instance_price",
    "ice_cotton": "ice_cotton_instance_price",
    "zce_cotton": "zce_cotton_instance_price"
}


def initialize_database():
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_salt BLOB NOT NULL,
                password_hash BLOB NOT NULL,
                mail_address TEXT,
                mail_address_verified INTEGER NOT NULL DEFAULT 0,
                company_name TEXT,
                company_address TEXT,
                company_name_zh TEXT,
                company_address_zh TEXT,
                foreign_bank_account TEXT,
                cny_bank_account TEXT
            )"""
        )
        user_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(users)")
        }
        for column in (
            "mail_address",
            "company_name",
            "company_address",
            "company_name_zh",
            "company_address_zh",
            "foreign_bank_account",
            "cny_bank_account",
        ):
            if column not in user_columns:
                connection.execute(
                    f"ALTER TABLE users ADD COLUMN {column} TEXT")
        if "mail_address_verified" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN mail_address_verified INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(
            """UPDATE users SET mail_address =
               substr(mail_address, 1, instr(mail_address, '@')) ||
               lower(substr(mail_address, instr(mail_address, '@') + 1))
               WHERE mail_address_verified = 1 AND instr(mail_address, '@') > 0
                 AND substr(mail_address, instr(mail_address, '@') + 1) !=
                     lower(substr(mail_address, instr(mail_address, '@') + 1)) COLLATE BINARY"""
        )
        connection.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS verified_user_mail_address
               ON users(mail_address COLLATE NOCASE) WHERE mail_address_verified = 1"""
        )
        initialize_mail_tables(connection)
        connection.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                expires_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                filename TEXT NOT NULL,
                content_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                content BLOB NOT NULL,
                ai_analysis TEXT,
                ai_model TEXT,
                ai_analyzed_at TEXT
            )"""
        )
        upload_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(uploads)")
        }
        migrations = {
            "user_id": "INTEGER REFERENCES users(id)",
            "ai_analysis": "TEXT",
            "ai_model": "TEXT",
            "ai_analyzed_at": "TEXT",
        }
        for column, definition in migrations.items():
            if column not in upload_columns:
                connection.execute(
                    f"ALTER TABLE uploads ADD COLUMN {column} {definition}"
                )
        initialize_cotton_quotations(connection)
        initialize_product_price_tables(connection)
        initialize_marketing_tables(connection)
        initialize_orders(connection)
        initialize_sales(connection)
        initialize_order_documents(connection)
        initialize_suppliers(connection)
        initialize_order_related_documents(connection)
        initialize_waybills(connection)
        initialize_goods_transfers(connection)
        initialize_sale_invoices(connection)
        backfill_origin_certificate_waybills(connection)
        initialize_receipts(connection)
        initialize_payments(connection)
        initialize_account_related_documents(connection)


def sender_address(sender):
    if "\r" in sender or "\n" in sender:
        return ""
    message = HeaderParser(policy=policy.default).parsestr(
        f"From: {sender}\n\n")
    headers = message.get_all("From", [])
    if len(headers) != 1 or headers[0].defects or len(headers[0].addresses) != 1:
        return ""
    address = headers[0].addresses[0]
    return f"{address.username}@{address.domain.lower()}" if address.username and address.domain else ""


def initialize_mail_tables(connection):
    user_columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    if "mail_read_key" not in user_columns:
        connection.execute("ALTER TABLE users ADD COLUMN mail_read_key TEXT")
    for (user_id,) in connection.execute(
        """SELECT id FROM users WHERE mail_address_verified = 1
           AND mail_address IS NOT NULL AND mail_address != ''
           AND (mail_read_key IS NULL OR mail_read_key = '')"""
    ).fetchall():
        connection.execute(
            "UPDATE users SET mail_read_key = ? WHERE id = ?",
            (secrets.token_urlsafe(32), user_id),
        )
    connection.execute(
        "UPDATE users SET mail_read_key = NULL WHERE mail_address_verified != 1 OR mail_address IS NULL OR mail_address = ''"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS received_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mailbox TEXT NOT NULL,
            uid_validity TEXT NOT NULL,
            uid TEXT NOT NULL,
            sender TEXT NOT NULL,
            sender_address TEXT,
            subject TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            body_text TEXT,
            body_html TEXT,
            received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(mailbox, uid_validity, uid)
        )"""
    )
    columns = {row[1] for row in connection.execute(
        "PRAGMA table_info(received_emails)")}
    if "sender_address" not in columns:
        connection.execute(
            "ALTER TABLE received_emails ADD COLUMN sender_address TEXT")
    for column, definition in {
        "attachment_key_verified": "INTEGER NOT NULL DEFAULT 0",
        "attachment_key_fingerprint": "TEXT",
    }.items():
        if column not in columns:
            connection.execute(f"ALTER TABLE received_emails ADD COLUMN {column} {definition}")
    for email_id, sender in connection.execute(
        "SELECT id, sender FROM received_emails WHERE sender_address IS NULL"
    ).fetchall():
        connection.execute(
            "UPDATE received_emails SET sender_address = ? WHERE id = ?",
            (sender_address(sender), email_id),
        )
    connection.execute(
        """UPDATE received_emails SET sender_address =
           substr(sender_address, 1, instr(sender_address, '@')) ||
           lower(substr(sender_address, instr(sender_address, '@') + 1))
           WHERE instr(sender_address, '@') > 0
             AND substr(sender_address, instr(sender_address, '@') + 1) !=
                 lower(substr(sender_address, instr(sender_address, '@') + 1)) COLLATE BINARY"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS received_email_sender ON received_emails(sender_address)"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS received_email_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_id INTEGER NOT NULL REFERENCES received_emails(id),
            filename TEXT,
            content_type TEXT NOT NULL,
            content BLOB NOT NULL
        )"""
    )
    attachment_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(received_email_attachments)")
    }
    for column, definition in {
        "owner_user_id": "INTEGER",
        "processing_status": "TEXT NOT NULL DEFAULT 'pending'",
        "analysis_json": "TEXT",
        "processing_error": "TEXT",
        "related_document_id": "INTEGER",
        "source_upload_id": "INTEGER",
    }.items():
        if column not in attachment_columns:
            connection.execute(
                f"ALTER TABLE received_email_attachments ADD COLUMN {column} {definition}"
            )
    if "owner_user_id" not in attachment_columns:
        connection.execute(
            """UPDATE received_email_attachments SET owner_user_id = (
               SELECT u.id FROM received_emails e JOIN users u
                 ON u.mail_address = e.sender_address COLLATE BINARY
               WHERE e.id = received_email_attachments.email_id
                 AND u.mail_address_verified = 1)"""
        )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mail_verification_codes (
            user_id INTEGER PRIMARY KEY REFERENCES users(id),
            address TEXT NOT NULL,
            salt BLOB NOT NULL,
            code_hash BLOB NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mail_key_view_codes (
            user_id INTEGER PRIMARY KEY REFERENCES users(id),
            address TEXT NOT NULL,
            key_fingerprint TEXT NOT NULL,
            salt BLOB NOT NULL,
            code_hash BLOB NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mail_verification_rate_limits (
            address TEXT PRIMARY KEY COLLATE NOCASE,
            last_sent_at INTEGER NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mail_verification_user_rate_limits (
            user_id INTEGER PRIMARY KEY REFERENCES users(id),
            last_sent_at INTEGER NOT NULL
        )"""
    )


def mail_key_fingerprint(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest() if key else None


def initialize_product_price_tables(connection):
    for table in PRODUCT_PRICE_TABLES.values():
        connection.execute(
            f"""CREATE TABLE IF NOT EXISTS {table} (
                fetched_date TEXT PRIMARY KEY,
                quote_date TEXT NOT NULL,
                price REAL NOT NULL,
                currency TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )


def initialize_marketing_tables(connection):
    for market_table in MARKETING_PRICE_TABLE.values():
        connection.execute(
            f"""CREATE TABLE IF NOT EXISTS {market_table} (
            fetched_date TEXT PRIMARY KEY,
            quote_date TEXT NOT NULL,
            price REAL NOT NULL,
            currency TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
        )


def initialize_goods_transfers(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS goods_transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id INTEGER NOT NULL UNIQUE,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            sale_id INTEGER NOT NULL,
            BL_NUMBER TEXT NOT NULL,
            net_weight_kg TEXT NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS goods_transfer_containers (
            transfer_id INTEGER NOT NULL,
            order_id INTEGER NOT NULL,
            BL_NUMBER TEXT NOT NULL,
            container_number TEXT NOT NULL,
            UNIQUE(order_id, BL_NUMBER, container_number)
        )"""
    )
    transfer_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(goods_transfers)")
    }
    for column, definition in {
        "approved": "INTEGER NOT NULL DEFAULT 0",
        "approved_at": "TEXT",
    }.items():
        if column not in transfer_columns:
            connection.execute(
                f"ALTER TABLE goods_transfers ADD COLUMN {column} {definition}"
            )


def initialize_sale_invoices(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            sale_id INTEGER NOT NULL,
            buyer_name TEXT NOT NULL,
            BL_NUMBER TEXT NOT NULL,
            invoice_no TEXT NOT NULL UNIQUE,
            payable_weight_kg TEXT NOT NULL,
            payable_amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            invoice_pdf BLOB NOT NULL,
            packing_pdf BLOB NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_invoice_containers (
            invoice_id INTEGER NOT NULL,
            order_id INTEGER NOT NULL,
            BL_NUMBER TEXT NOT NULL,
            container_number TEXT NOT NULL,
            UNIQUE(order_id, BL_NUMBER, container_number)
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_invoice_sequences (
            prefix TEXT PRIMARY KEY,
            next_number INTEGER NOT NULL
        )"""
    )


def get_daily_product_price(product, fetched_date):
    table = PRODUCT_PRICE_TABLES.get(product)
    if table is None:
        raise ValueError("Invalid market product")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        initialize_product_price_tables(connection)
        row = connection.execute(
            f"""SELECT quote_date, price, currency
                FROM {table}
                WHERE fetched_date = ?""",
            (fetched_date,),
        ).fetchone()
    if row is None:
        return None
    return {"date": row[0], "price": row[1], "currency": row[2]}

def get_marketing_price(asset, fetched_date):
    table = MARKETING_PRICE_TABLE.get(asset)
    if table is None:
        raise ValueError("Invalid marketing asset")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        initialize_marketing_tables(connection)
        row = connection.execute(
            f"""SELECT quote_date, price, currency
                FROM {table}
                WHERE fetched_date = ?""",
            (fetched_date,),
        ).fetchone()
    if row is None:
        return None
    return {"date": row[0], "price": row[1], "currency": row[2]}

def get_recent_marketing_price(asset):
    table = MARKETING_PRICE_TABLE.get(asset)
    if table is None:
        raise ValueError("Invalid marketing asset")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        initialize_marketing_tables(connection)
        row = connection.execute(
            f"""SELECT quote_date, price, currency
                FROM {table}
                ORDER BY fetched_date DESC
                LIMIT 1"""
        ).fetchone()
    if row is None:
        return None
    return {"date": row[0], "price": row[1], "currency": row[2]}


def save_daily_product_price(product, fetched_date, quote_date, price, currency):
    table = PRODUCT_PRICE_TABLES.get(product)
    if table is None:
        raise ValueError("Invalid market product")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        initialize_product_price_tables(connection)
        connection.execute(
            f"""INSERT INTO {table} (fetched_date, quote_date, price, currency)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fetched_date) DO UPDATE SET
                    quote_date = excluded.quote_date,
                    price = excluded.price,
                    currency = excluded.currency,
                    updated_at = CURRENT_TIMESTAMP""",
            (fetched_date, quote_date, price, currency),
        )

def save_marketing_price(asset, fetched_date, quote_date, price, currency):
    table = MARKETING_PRICE_TABLE.get(asset)
    if table is None:
        raise ValueError("Invalid marketing asset")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        initialize_marketing_tables(connection)
        connection.execute(
            f"""INSERT INTO {table} (fetched_date, quote_date, price, currency)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fetched_date) DO UPDATE SET
                    quote_date = excluded.quote_date,
                    price = excluded.price,
                    currency = excluded.currency,
                    updated_at = CURRENT_TIMESTAMP""",
            (fetched_date, quote_date, price, currency),
        )

def initialize_orders(connection):
    quotation_column_types = {
        column: kind
        for config in excel_analysis.QUOTATION_SHEETS
        for column, _header, kind in config["columns"]
    }
    quotation_columns = ", ".join(
        f"{column} {kind}" for column, kind in quotation_column_types.items()
    )
    connection.execute(
        f"""CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            source_quotation_id INTEGER,
            source_quotation_product TEXT,
            {quotation_columns},
            quotation_date TEXT,
            delivery_date TEXT,
            source_filename TEXT,
            source_sheet_name TEXT,
            benchmark_source TEXT NOT NULL,
            quantity_tons REAL NOT NULL,
            package_unit TEXT NOT NULL DEFAULT 'BAGS',
            supplier_price_usd_per_ton REAL NOT NULL,
            supplier_quote_basis TEXT NOT NULL,
            pricing_inputs TEXT NOT NULL,
            pricing_result TEXT NOT NULL
        )"""
    )
    columns = {row[1]
               for row in connection.execute("PRAGMA table_info(orders)")}
    for column, definition in {
        "source_quotation_id": "INTEGER",
        "source_quotation_product": "TEXT",
        "delivery_date": "TEXT",
        "package_unit": "TEXT NOT NULL DEFAULT 'BAGS'",
        "supplier_id": "INTEGER",
        "intermediary_id": "INTEGER",
        "sales_profit_inputs": "TEXT NOT NULL DEFAULT '{}'",
    }.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE orders ADD COLUMN {column} {definition}")
            columns.add(column)
    for column, kind in quotation_column_types.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE orders ADD COLUMN {column} {kind}")
            columns.add(column)
    connection.execute(
        """UPDATE orders
           SET origin = COALESCE(origin, (
                   SELECT q.origin FROM cotton_quotation_summary AS q
                   WHERE q.row_number = orders.source_quotation_id
               )),
               product = COALESCE(product, (
                   SELECT q.product FROM cotton_quotation_summary AS q
                   WHERE q.row_number = orders.source_quotation_id
               ))
           WHERE source_quotation_id IS NOT NULL
             AND (origin IS NULL OR product IS NULL)"""
    )


def initialize_sales(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS company_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            company_name TEXT NOT NULL,
            company_address TEXT NOT NULL,
            company_name_zh TEXT,
            company_address_zh TEXT,
            foreign_bank_account TEXT,
            cny_bank_account TEXT
        )"""
    )
    profile_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(company_profiles)")
    }
    for column in ("company_name_zh", "company_address_zh"):
        if column not in profile_columns:
            connection.execute(
                f"ALTER TABLE company_profiles ADD COLUMN {column} TEXT")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER REFERENCES orders(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            buyer_id INTEGER NOT NULL REFERENCES suppliers(id),
            seller_name TEXT NOT NULL,
            seller_address TEXT NOT NULL,
            seller_foreign_bank_account TEXT,
            seller_cny_bank_account TEXT,
            buyer_name TEXT NOT NULL,
            buyer_address TEXT NOT NULL,
            product TEXT,
            currency TEXT NOT NULL,
            price_unit TEXT NOT NULL,
            unit_price TEXT NOT NULL,
            quantity TEXT NOT NULL,
            quantity_unit TEXT,
            total_amount TEXT,
            delivery_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    sales_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(sales)")
    }
    for column in (
        "quantity_unit", "total_amount", "price_currency", "seller_id",
        "price_term", "delivery_place", "delivery_place_zh", "fx_cny_per_usd",
    ):
        if column not in sales_columns:
            connection.execute(f"ALTER TABLE sales ADD COLUMN {column} TEXT")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_waybills (
            sale_id INTEGER NOT NULL REFERENCES sales(id),
            BL_NUMBER TEXT NOT NULL,
            quantity TEXT NOT NULL,
            quantity_unit TEXT NOT NULL,
            PRIMARY KEY (sale_id, BL_NUMBER)
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_orders (
            sale_id INTEGER NOT NULL REFERENCES sales(id),
            order_id INTEGER NOT NULL REFERENCES orders(id),
            PRIMARY KEY (sale_id, order_id)
        )"""
    )
    if "order_id" in sales_columns:
        connection.execute(
            """INSERT OR IGNORE INTO sale_orders (sale_id, order_id)
               SELECT id, order_id FROM sales
               WHERE order_id IS NOT NULL AND order_id != 0"""
        )


def initialize_suppliers(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS suppliers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            short_name TEXT NOT NULL,
            company_name TEXT NOT NULL,
            company_address TEXT NOT NULL,
            bank_account TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )


def initialize_order_documents(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS order_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            document_type TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            content BLOB NOT NULL,
            UNIQUE(order_id, document_type)
        )"""
    )
def initialize_account_related_documents(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS account_related_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            order_or_sale_id INTEGER NOT NULL,
            belonging TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            content BLOB NOT NULL,
            analysis_json TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )


def initialize_order_related_documents(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS order_related_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            category TEXT,
            analysis_json TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            content BLOB NOT NULL
        )"""
    )
    columns = {
        row[1] for row in connection.execute(
            "PRAGMA table_info(order_related_documents)"
        )
    }
    for column, definition in {
        "analysis_status": "TEXT NOT NULL DEFAULT 'pending'",
        "summary": "TEXT",
        "recognized_text": "TEXT",
    }.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE order_related_documents ADD COLUMN {column} {definition}"
            )
    connection.execute(
        """INSERT INTO order_related_documents
           (order_id, user_id, filename, content_type, size_bytes, category,
            analysis_json, analysis_status, recognized_text, content, created_at)
           SELECT order_id, user_id, filename, content_type, size_bytes,
                  NULL, NULL, 'pending', NULL, content, created_at
           FROM order_documents
           WHERE document_type = 'related_documents'"""
    )
    connection.execute(
        "DELETE FROM order_documents WHERE document_type = 'related_documents'"
    )
    legacy_failures = connection.execute(
        """SELECT id, analysis_json FROM order_related_documents
           WHERE analysis_status = 'complete' AND analysis_json LIKE '%analysis_unavailable%'"""
    ).fetchall()
    for document_id, raw_analysis in legacy_failures:
        try:
            analysis = json.loads(raw_analysis)
        except json.JSONDecodeError:
            logging.warning(
                "Invalid stored analysis for document %s", document_id)
            continue
        if isinstance(analysis, dict) and analysis.get("status") == "analysis_unavailable":
            connection.execute(
                "UPDATE order_related_documents SET analysis_status = 'failed' WHERE id = ?",
                (document_id,),
            )


def initialize_waybills(connection):
    columns = {
        row[1]: row for row in connection.execute("PRAGMA table_info(waybills)")
    }
    migrating = bool(columns and not columns["BL_NUMBER"][5])
    if migrating:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT * FROM waybills ORDER BY id").fetchall()
        names = list(columns)
        legacy = [dict(zip(names, row)) for row in rows]
        owners = {}
        merged = {}
        for row in legacy:
            number = (row["BL_NUMBER"] or "").strip()
            if not number:
                raise ValueError(
                    "Cannot migrate waybills with an empty BL_NUMBER")
            if number in owners and owners[number] != row["order_id"]:
                raise ValueError(
                    "Cannot migrate a BL_NUMBER belonging to multiple orders")
            owners[number] = row["order_id"]
            values = merged.setdefault(number, {})
            for field in (*WAYBILL_FIELDS[1:], "product", "origin"):
                value = row.get(field)
                if value not in (None, ""):
                    if field in values and values[field] != value:
                        raise ValueError(
                            f"Cannot migrate conflicting {field} for a BL_NUMBER")
                    values[field] = value
        connection.execute("ALTER TABLE waybills RENAME TO legacy_waybills")
    else:
        legacy = []
    connection.execute(
        """CREATE TABLE IF NOT EXISTS waybills (
            BL_NUMBER TEXT NOT NULL PRIMARY KEY CHECK (length(trim(BL_NUMBER)) > 0),
            order_id INTEGER NOT NULL,
            BL_NET_WEIGHT TEXT,
            GROSS_WEIGHT TEXT,
            WEIGHT_UNIT TEXT,
            DEPARTURE_DATE TEXT,
            ARRIVAL_DATE TEXT,
            PACK_NUMBER TEXT,
            PACK_UNIT TEXT,
            VOYAGE_NUMBER TEXT,
            COO_INOVICE_NUMBER TEXT,
            COO_INVOICE_DATE TEXT,
            COO_NUMBER TEXT,
            PHYTOSANITARY_NUMBER TEXT,
            VESSEL TEXT,
            PORT_OF_LOADING TEXT,
            PORT_OF_DISCHARGE TEXT,
            COUNTRY_OF_ORIGIN TEXT,
            ISSUE_DATE TEXT,
            CONSIGNEE TEXT,
            WAREHOUSE_RECEIPT_JSON TEXT,
            product TEXT,
            origin TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_sequence INTEGER NOT NULL DEFAULT 0
        )"""
    )
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(waybills)")
    }
    for column in (
        "product", "origin", "GROSS_WEIGHT", "WAREHOUSE_RECEIPT_JSON",
        *WAYBILL_FIELDS[11:],
    ):
        if column not in columns:
            connection.execute(
                f"ALTER TABLE waybills ADD COLUMN {column} TEXT")
    if "updated_sequence" not in columns:
        connection.execute(
            "ALTER TABLE waybills ADD COLUMN updated_sequence INTEGER NOT NULL DEFAULT 0"
        )
    if "created_by_coo" not in columns:
        connection.execute(
            "ALTER TABLE waybills ADD COLUMN created_by_coo INTEGER NOT NULL DEFAULT 0"
        )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS waybill_documents (
            related_document_id INTEGER NOT NULL PRIMARY KEY,
            BL_NUMBER TEXT NOT NULL REFERENCES waybills(BL_NUMBER)
        )"""
    )
    for row in legacy:
        number = row["BL_NUMBER"].strip()
        fields = [field for field in WAYBILL_FIELDS if field != "BL_NUMBER"]
        connection.execute(
            f"""INSERT INTO waybills
                (BL_NUMBER, order_id, {', '.join(fields)}, product, origin, created_at, updated_at)
                VALUES (?, ?, {', '.join('?' for _ in fields)}, ?, ?, ?, ?)
                ON CONFLICT(BL_NUMBER) DO UPDATE SET
                {', '.join(f"{field} = COALESCE(NULLIF(waybills.{field}, ''), excluded.{field})" for field in (*fields, 'product', 'origin'))}""",
            (number, row["order_id"], *(row.get(field) for field in fields),
             row.get("product"), row.get("origin"), row["created_at"], row["updated_at"]),
        )
        connection.execute(
            "INSERT INTO waybill_documents (related_document_id, BL_NUMBER) VALUES (?, ?)",
            (row["related_document_id"], number),
        )
    if migrating:
        connection.execute("DROP TABLE legacy_waybills")
    connection.execute(
        """UPDATE waybills
           SET product = COALESCE(product, (
                   SELECT o.product FROM orders AS o WHERE o.id = waybills.order_id
               )),
               origin = COALESCE(origin, (
                   SELECT o.origin FROM orders AS o WHERE o.id = waybills.order_id
               ))
           WHERE product IS NULL OR origin IS NULL"""
    )


def initialize_cotton_quotations(connection):
    template_path = COTTON_QUOTATION_PATH
    connection.execute("DROP TABLE IF EXISTS cotton_quotation_prices")
    connection.execute("DROP TABLE IF EXISTS cotton_quotation_strength")
    for sheet_config in excel_analysis.QUOTATION_SHEETS:
        column_definitions = ", ".join(
            f"{column} {column_type}"
            for column, _header, column_type in sheet_config["columns"]
        )
        connection.execute(
            f"""CREATE TABLE IF NOT EXISTS {sheet_config["table"]} (
                row_number INTEGER PRIMARY KEY,
                {column_definitions},
                quotation_date TEXT,
                source_upload_id INTEGER,
                source_sheet_name TEXT,
                source_row_number INTEGER,
                source_filename TEXT
            )"""
        )

    for sheet_config in excel_analysis.QUOTATION_SHEETS:
        table = sheet_config["table"]
        table_columns = {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        source_migrations = {
            "quotation_date": "TEXT",
            "source_upload_id": "INTEGER",
            "source_sheet_name": "TEXT",
            "source_row_number": "INTEGER",
            "source_filename": "TEXT",
            "owner_user_id": "INTEGER",
        }
        for column, definition in source_migrations.items():
            if column not in table_columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        for column, _header, kind in sheet_config["columns"]:
            if column not in table_columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    summary_table = excel_analysis.COTTON_QUOTATION_SHEETS[0]["table"]
    backfill_cotton_quotation_dates(connection)
    for sheet_config in excel_analysis.QUOTATION_SHEETS:
        connection.execute(
            f"""UPDATE {sheet_config['table']}
                SET source_sheet_name = COALESCE(source_sheet_name, ?),
                    source_row_number = COALESCE(source_row_number, row_number),
                    source_filename = COALESCE(source_filename, ?)
                WHERE owner_user_id IS NULL""",
            (sheet_config["worksheet"], template_path.name),
        )
        connection.execute(
            f"""CREATE UNIQUE INDEX IF NOT EXISTS {sheet_config['key']}_quotation_source_row
                ON {sheet_config['table']}
                (source_upload_id, source_sheet_name, source_row_number)"""
        )

    if all(connection.execute(
        f"SELECT EXISTS (SELECT 1 FROM {sheet_config['table']})"
    ).fetchone()[0] for sheet_config in excel_analysis.QUOTATION_SHEETS):
        return
    if not template_path.is_file():
        logging.warning(
            "Cotton quotation workbook is missing: %s", template_path)
        return

    workbook = load_workbook(template_path, read_only=True, data_only=True)
    try:
        for sheet_config in excel_analysis.QUOTATION_SHEETS:
            worksheet_name = sheet_config["worksheet"]
            if worksheet_name not in workbook.sheetnames:
                continue
            worksheet = workbook[worksheet_name]
            headers = next(
                worksheet.iter_rows(min_row=1, max_row=1, values_only=True),
                None,
            )
            columns = tuple(
                column for column, _header, _column_type in sheet_config["columns"]
            )
            field_by_header = {
                excel_analysis.normalize_cotton_quotation_header(header): column
                for column, header, _column_type in sheet_config["columns"]
            }
            header_indexes = {
                field_by_header[excel_analysis.normalize_cotton_quotation_header(
                    header)]: index
                for index, header in enumerate(headers or ())
                if excel_analysis.normalize_cotton_quotation_header(header) in field_by_header
            }
            if "processor" not in header_indexes or "origin" not in header_indexes:
                logging.warning(
                    "Could not map quotation worksheet %s", worksheet_name)
                continue
            if connection.execute(
                f"SELECT EXISTS (SELECT 1 FROM {sheet_config['table']})"
            ).fetchone()[0]:
                continue
            stored_columns = (
                "row_number",
                *columns,
                "source_upload_id",
                "source_sheet_name",
                "source_row_number",
                "source_filename",
            )
            placeholders = ", ".join("?" for _ in stored_columns)
            insert_sql = (
                f"INSERT INTO {sheet_config['table']} "
                f"({', '.join(stored_columns)}) VALUES ({placeholders})"
            )
            records = []
            for row_number, row in enumerate(
                worksheet.iter_rows(min_row=2, values_only=True), start=1
            ):
                if all(value is None for value in row):
                    continue
                values = [
                    row[header_indexes[column]
                        ] if column in header_indexes else None
                    for column in columns
                ]
                if "product" in header_indexes:
                    values[columns.index("product")
                           ] = row[header_indexes["product"]]
                elif "product" in columns:
                    values[columns.index("product")] = sheet_config.get(
                        "product", "")
                batch_index = columns.index(
                    "batch_number") if "batch_number" in columns else None
                if batch_index is not None and values[batch_index] is not None:
                    values[batch_index] = str(values[batch_index])
                records.append(
                    (
                        row_number,
                        *values,
                        None,
                        worksheet_name,
                        row_number,
                        template_path.name,
                    )
                )
            connection.executemany(insert_sql, records)
    finally:
        workbook.close()


def reset_trade_data():
    quotation_tables = {
        sheet_config["table"] for sheet_config in excel_analysis.QUOTATION_SHEETS
    } | {"cotton_quotation_prices", "cotton_quotation_strength"}
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        for table in (
            "waybill_documents",
            "waybills",
            "order_related_documents",
            "order_documents",
            "orders",
            "uploads",
        ):
            connection.execute(f"DELETE FROM {table}")
        for table in quotation_tables:
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        for table in (
            "waybills",
            "order_related_documents",
            "order_documents",
            "orders",
            "uploads",
            *quotation_tables,
        ):
            connection.execute(
                "DELETE FROM sqlite_sequence WHERE name = ?", (table,)
            )
        initialize_cotton_quotations(connection)


def backfill_cotton_quotation_dates(connection):
    table = excel_analysis.COTTON_QUOTATION_SHEETS[0]["table"]
    connection.execute(
        f"""UPDATE {table}
            SET quotation_date = (
                SELECT date(uploaded_at) FROM uploads
                WHERE uploads.id = {table}.source_upload_id
            )
            WHERE quotation_date IS NULL
              AND EXISTS (
                  SELECT 1 FROM uploads
                  WHERE uploads.id = {table}.source_upload_id
                    AND date(uploaded_at) IS NOT NULL
              )"""
    )


def get_current_user(token_hash, now):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT users.id, users.username FROM sessions
               JOIN users ON users.id = sessions.user_id
               WHERE sessions.token_hash = ? AND sessions.expires_at > ?""",
            (token_hash, now),
        ).fetchone()


def create_session(token_hash, user_id, expires_at, now):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            "DELETE FROM sessions WHERE expires_at <= ?", (now,))
        connection.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash, user_id, expires_at),
        )


def get_user_auth_record(username):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            "SELECT id, username, password_salt, password_hash "
            "FROM users WHERE username = ?",
            (username,),
        ).fetchone()


def create_user(username, salt, password_hash):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "INSERT INTO users (username, password_salt, password_hash) "
            "VALUES (?, ?, ?)",
            (username, sqlite3.Binary(salt), sqlite3.Binary(password_hash)),
        )
        return cursor.lastrowid


def get_user_profile(user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        row = connection.execute(
            """SELECT username, mail_address, mail_address_verified, company_name, company_address, company_name_zh, company_address_zh,
                      foreign_bank_account, cny_bank_account
               FROM users WHERE id = ?""",
            (user_id,),
        ).fetchone()
        pending = connection.execute(
            """SELECT address FROM mail_verification_codes
               WHERE user_id = ? AND expires_at > CAST(strftime('%s', 'now') AS INTEGER)""",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    result = dict(zip(
        (
            "username",
            "mail_address",
            "mail_address_verified",
            "company_name",
            "company_address",
            "company_name_zh",
            "company_address_zh",
            "foreign_bank_account",
            "cny_bank_account",
        ),
        row,
    ))
    result["mail_address_verified"] = bool(result["mail_address_verified"])
    result["pending_mail_address"] = pending[0] if pending else None
    return result


def update_user_profile(user_id, fields):
    required = (
        "company_name",
        "company_address",
        "foreign_bank_account",
        "cny_bank_account",
    )
    optional = ("company_name_zh", "company_address_zh", "mail_address")
    if (
        not (set(required) <= fields.keys()
             or fields.keys() == {"mail_address"})
        or fields.keys() - set(required + optional)
    ):
        raise ValueError("Invalid profile fields")
    columns = tuple(column for column in required +
                    optional if column in fields)
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            f"UPDATE users SET {', '.join(f'{column} = ?' for column in columns)}"
            f"{', mail_address_verified = 0, mail_read_key = NULL' if 'mail_address' in fields else ''} "
            "WHERE id = ?",
            (*(fields[column] for column in columns), user_id),
        )
        if "mail_address" in fields:
            connection.execute(
                "DELETE FROM mail_verification_codes WHERE user_id = ?", (user_id,))
            connection.execute(
                "DELETE FROM mail_key_view_codes WHERE user_id = ?", (user_id,))
        return cursor.rowcount


def update_user_password(user_id, salt, password_hash):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "UPDATE users SET password_salt = ?, password_hash = ? WHERE id = ?",
            (sqlite3.Binary(salt), sqlite3.Binary(password_hash), user_id),
        )
        return cursor.rowcount


def list_suppliers(user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        rows = connection.execute(
            """SELECT id, short_name, company_name, company_address,
                      bank_account, created_at
               FROM suppliers
               WHERE user_id = ?
               ORDER BY short_name COLLATE NOCASE, id""",
            (user_id,),
        ).fetchall()
    return [
        dict(zip(
            (
                "id",
                "short_name",
                "company_name",
                "company_address",
                "bank_account",
                "created_at",
            ),
            row,
        ))
        for row in rows
    ]


def create_supplier(user_id, fields):
    expected = {
        "short_name",
        "company_name",
        "company_address",
        "bank_account",
    }
    if fields.keys() != expected:
        raise ValueError("Invalid supplier fields")
    if not all(fields[key].strip() for key in (
        "short_name", "company_name", "company_address"
    )):
        raise ValueError("Required supplier fields are missing")
    if any(len(value) > 2000 for value in fields.values()):
        raise ValueError("Supplier fields are too long")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """INSERT INTO suppliers
               (user_id, short_name, company_name, company_address, bank_account)
               VALUES (?, ?, ?, ?, ?)""",
            (
                user_id,
                fields["short_name"].strip(),
                fields["company_name"].strip(),
                fields["company_address"].strip(),
                fields["bank_account"].strip() or None,
            ),
        )
        supplier_id = cursor.lastrowid
        row = connection.execute(
            """SELECT id, short_name, company_name, company_address,
                      bank_account, created_at
               FROM suppliers WHERE id = ? AND user_id = ?""",
            (supplier_id, user_id),
        ).fetchone()
    return dict(zip(
        (
            "id",
            "short_name",
            "company_name",
            "company_address",
            "bank_account",
            "created_at",
        ),
        row,
    ))


def update_supplier(user_id, supplier_id, fields):
    expected = {
        "short_name",
        "company_name",
        "company_address",
        "bank_account",
    }
    if fields.keys() != expected:
        raise ValueError("Invalid supplier fields")
    if not all(fields[key].strip() for key in (
        "short_name", "company_name", "company_address"
    )):
        raise ValueError("Required supplier fields are missing")
    if any(len(value) > 2000 for value in fields.values()):
        raise ValueError("Supplier fields are too long")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            """UPDATE suppliers
               SET short_name = ?, company_name = ?, company_address = ?, bank_account = ?
               WHERE id = ? AND user_id = ?""",
            (
                fields["short_name"].strip(),
                fields["company_name"].strip(),
                fields["company_address"].strip(),
                fields["bank_account"].strip() or None,
                supplier_id,
                user_id,
            ),
        )
        row = connection.execute(
            """SELECT id, short_name, company_name, company_address,
                      bank_account, created_at
               FROM suppliers WHERE id = ? AND user_id = ?""",
            (supplier_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return dict(zip(
        (
            "id",
            "short_name",
            "company_name",
            "company_address",
            "bank_account",
            "created_at",
        ),
        row,
    ))


def supplier_belongs_to_user(user_id, supplier_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            "SELECT 1 FROM suppliers WHERE id = ? AND user_id = ?",
            (supplier_id, user_id),
        ).fetchone() is not None


def delete_session(token_hash):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
        )


def get_cotton_quotations(user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        sheets = {}
        for sheet_config in excel_analysis.QUOTATION_SHEETS:
            columns = (
                "row_number",
                *(
                    column
                    for column, _header, _column_type in sheet_config["columns"]
                ),
                "quotation_date",
                "source_filename",
                "source_sheet_name",
            )
            cursor = connection.execute(
                f"""SELECT {', '.join(f'q.{column}' for column in columns)},
                           CASE WHEN u.user_id = ? OR q.owner_user_id = ? THEN 1 ELSE 0 END,
                           EXISTS (
                               SELECT 1 FROM orders AS o
                               WHERE o.source_quotation_id = q.row_number
                                 AND o.source_quotation_product = ?
                           )
                    FROM {sheet_config["table"]} AS q
                    LEFT JOIN uploads AS u ON u.id = q.source_upload_id
                    ORDER BY q.quotation_date IS NULL, q.quotation_date DESC,
                             q.row_number DESC""",
                (user_id, user_id, {
                    "quotation_summary": "cotton",
                    "sesame": "sesame",
                    "peanut": "peanut",
                    "peanut_meal": "peanut_meal",
                }[sheet_config["key"]]),
            )
            sheets[sheet_config["key"]] = [
                {**dict(zip(columns, row[:-2])),
                 "editable": bool(row[-2]), "ordered": bool(row[-1])}
                for row in cursor.fetchall()
            ]
        return sheets


def update_cotton_quotation(row_number, user_id, values):
    allowed = {
        column for column, _header, _kind
        in excel_analysis.COTTON_QUOTATION_SHEETS[0]["columns"]
    } | {"quotation_date"}
    if not values or not values.keys() <= allowed:
        raise ValueError("Invalid quotation fields")
    assignments = ", ".join(f"{column} = ?" for column in values)
    table = excel_analysis.COTTON_QUOTATION_SHEETS[0]["table"]
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            f"""UPDATE {table} SET {assignments}
                WHERE row_number = ? AND (owner_user_id = ? OR EXISTS (
                    SELECT 1 FROM uploads
                    WHERE uploads.id = {table}.source_upload_id AND uploads.user_id = ?
                ))""",
            (*values.values(), row_number, user_id, user_id),
        )
        return cursor.rowcount


def list_orders(user_id, order_id=None):
    quotation_columns = list(dict.fromkeys(
        column
        for config in excel_analysis.QUOTATION_SHEETS
        for column, _header, _kind in config["columns"]
    ))
    columns = (
        "id", "created_at", "source_quotation_id", "source_quotation_product",
        *quotation_columns,
        "quotation_date", "delivery_date", "source_filename", "source_sheet_name", "benchmark_source",
        "quantity_tons", "package_unit", "supplier_price_usd_per_ton", "supplier_quote_basis",
        "supplier_id", "intermediary_id", "pricing_inputs", "pricing_result", "sales_profit_inputs",
    )
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        where = "user_id = ?" if order_id is None else "user_id = ? AND id = ?"
        params = (user_id,) if order_id is None else (user_id, order_id)
        rows = connection.execute(
            f"""SELECT {', '.join(f'o.{column}' for column in columns)},
                       s.short_name, s.company_name, s.company_address, s.bank_account,
                       i.short_name, i.company_name, i.company_address, i.bank_account
                FROM orders AS o
                LEFT JOIN suppliers AS s ON s.id = o.supplier_id
                LEFT JOIN suppliers AS i ON i.id = o.intermediary_id
                WHERE {'o.user_id = ?' if order_id is None else 'o.user_id = ? AND o.id = ?'}
                ORDER BY o.id DESC""",
            params,
        ).fetchall()
    orders = []
    for row in rows:
        order = dict(zip(
            (
                *columns,
                "supplier_short_name",
                "supplier_company_name",
                "supplier_address",
                "supplier_bank_account",
                "intermediary_short_name",
                "intermediary_company_name",
                "intermediary_address",
                "intermediary_bank_account",
            ),
            row,
        ))
        order["total_amount_usd"] = order["quantity_tons"] * order["supplier_price_usd_per_ton"] if order["quantity_tons"] and order["supplier_price_usd_per_ton"] else 0
        order["product_type"] = order["source_quotation_product"]
        order["pricing_inputs"] = json.loads(order["pricing_inputs"])
        order["pricing_result"] = json.loads(order["pricing_result"])
        order["sales_profit_inputs"] = json.loads(order["sales_profit_inputs"])
        orders.append(order)
    return orders


def update_sales_profit_inputs(user_id, order_id, inputs):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "UPDATE orders SET sales_profit_inputs = ? WHERE id = ? AND user_id = ?",
            (json.dumps(inputs, ensure_ascii=False,
             allow_nan=False), order_id, user_id),
        )
        return cursor.rowcount


def list_order_documents(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        rows = connection.execute(
            """SELECT id, document_type, filename, content_type, size_bytes, created_at
               FROM order_documents
               WHERE user_id = ? AND order_id = ?
               ORDER BY id DESC""",
            (user_id, order_id),
        ).fetchall()
    return [
        dict(zip(
            ("id", "document_type", "filename",
             "content_type", "size_bytes", "created_at"),
            row,
        ))
        for row in rows
    ]


def list_order_related_documents(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        rows = connection.execute(
            """SELECT id, filename, content_type, size_bytes, category,
                      analysis_json, analysis_status, summary, recognized_text,
                      created_at, wd.BL_NUMBER
               FROM order_related_documents d
               LEFT JOIN waybill_documents wd ON wd.related_document_id = d.id
               WHERE user_id = ? AND order_id = ?
               ORDER BY id DESC""",
            (user_id, order_id),
        ).fetchall()
    documents = []
    for row in rows:
        document = dict(zip(
            (
                "id",
                "filename",
                "content_type",
                "size_bytes",
                "category",
                "analysis_json",
                "analysis_status",
                "summary",
                "recognized_text",
                "created_at",
                "bound_waybill",
            ),
            row,
        ))
        try:
            document["analysis"] = (
                json.loads(document.pop("analysis_json"))
                if document["analysis_json"]
                else None
            )
        except json.JSONDecodeError:
            document["analysis"] = None
            document.pop("analysis_json", None)
        if document["analysis_status"] == "complete" and document["analysis"] is not None:
            if document["bound_waybill"]:
                document["binding_status"] = "bound"
            elif (
                document["category"] != "bill_of_lading"
                or document["analysis"].get("validation", {}).get("status") == "needs_review"
            ):
                document["binding_status"] = "pending"
        documents.append(document)
    return documents


WAYBILL_FIELDS = (
    "BL_NUMBER",
    "BL_NET_WEIGHT",
    "GROSS_WEIGHT",
    "WEIGHT_UNIT",
    "DEPARTURE_DATE",
    "ARRIVAL_DATE",
    "PACK_NUMBER",
    "PACK_UNIT",
    "VOYAGE_NUMBER",
    "COO_INOVICE_NUMBER",
    "COO_INVOICE_DATE",
    "COO_NUMBER",
    "PHYTOSANITARY_NUMBER",
    "VESSEL",
    "PORT_OF_LOADING",
    "PORT_OF_DISCHARGE",
    "COUNTRY_OF_ORIGIN",
    "ISSUE_DATE",
    "CONSIGNEE",
)


def _valid_review_fields(analysis):
    issues = analysis.get("validation", {}).get("issues", [])
    blocked = {
        str(issue["field"]).upper()
        for issue in issues
        if issue.get("field") and issue.get("type") in {
            "missing", "invalid_format", "conflict", "missing_evidence"
        }
    }
    for parser in ("coo_parser", "obl_parser", "phyto_parser"):
        blocked.update(
            str(field).upper()
            for field in analysis.get(parser, {}).get("conflicting_fields", [])
        )
        blocked.update(
            str(field).upper()
            for field in analysis.get(parser, {}).get("withheld_fields", [])
        )
    if "WEIGHT_UNIT" in blocked:
        blocked.update(("BL_NET_WEIGHT", "GROSS_WEIGHT"))
    candidates = {}
    for source in (analysis.get("fields") or {}, analysis.get("waybill") or {}):
        for name, value in source.items():
            if not isinstance(value, str) or not value.strip():
                continue
            canonical = name.upper() if name.upper() in WAYBILL_FIELDS else name
            candidates.setdefault(canonical, []).append(value.strip())
    valid = {}
    for name, values in candidates.items():
        if name.upper() in blocked or len({v.casefold() for v in values}) != 1:
            continue
        value = values[0]
        validator = FIELD_VALIDATORS.get(name)
        if validator and not validator.fullmatch(value):
            continue
        if any(ord(character) < 32 for character in value):
            continue
        valid[name] = value
    return valid


def _auto_create_reviewed_bill(connection, user_id, order_id, document_id, analysis):
    if analysis.get("category") != "bill_of_lading":
        return
    issues = analysis.get("validation", {}).get("issues", [])
    if not issues or any(
        issue.get("type") != "qwen_error" and not issue.get("field")
        or issue.get("field") == "category"
        for issue in issues
    ):
        return
    fields = _valid_review_fields(analysis)
    if not fields.get("BL_NUMBER"):
        return
    if connection.execute(
        "SELECT 1 FROM waybills WHERE order_id = ? LIMIT 1", (order_id,)
    ).fetchone():
        return
    safe_analysis = {"category": "bill_of_lading", "fields": fields}
    _merge_recognized_waybill(connection, user_id, order_id, document_id, safe_analysis)
    if safe_analysis.get("waybill_error"):
        analysis["waybill_error"] = safe_analysis["waybill_error"]


def _merge_recognized_waybill(connection, user_id, order_id, document_id, analysis, *, allow_create=False):
    category = analysis.get("category")
    analysis.pop("waybill_error", None)
    fields = analysis.get("fields") or {}
    recognized = analysis.get("waybill") or fields
    number = str(recognized.get("BL_NUMBER")
                 or fields.get("BL_NUMBER") or "").strip()
    if not number:
        analysis["waybill_error"] = "missing_bl_number"
        return
    linked = connection.execute(
        "SELECT BL_NUMBER FROM waybill_documents WHERE related_document_id = ?",
        (document_id,),
    ).fetchone()
    if linked and linked[0] != number:
        analysis["waybill_error"] = "bl_number_conflict"
        return
    existing = connection.execute(
        "SELECT order_id, WAREHOUSE_RECEIPT_JSON FROM waybills WHERE BL_NUMBER = ?", (
            number,)
    ).fetchone()
    if existing and existing[0] != order_id:
        analysis["waybill_error"] = "bl_number_conflict"
        return
    if not existing and category != "bill_of_lading" and not allow_create:
        analysis["waybill_error"] = "unmatched_number"
        return
    if category == "warehouse_manifest" and existing and existing[1] and (
        json.loads(existing[1]) != analysis.get("warehouse_receipt")
    ):
        if connection.execute(
            "SELECT 1 FROM sale_invoices WHERE order_id = ? AND BL_NUMBER = ? LIMIT 1",
            (order_id, number),
        ).fetchone():
            analysis["waybill_error"] = "warehouse_invoice_locked"
            return
        if connection.execute(
            "SELECT 1 FROM goods_transfers WHERE order_id = ? AND BL_NUMBER = ? LIMIT 1",
            (order_id, number),
        ).fetchone():
            analysis["waybill_error"] = "warehouse_transfer_locked"
            return
    order = connection.execute(
        "SELECT product, origin FROM orders WHERE id = ? AND user_id = ?",
        (order_id, user_id),
    ).fetchone()
    if order is None:
        return
    if category == "warehouse_manifest":
        receipt = analysis.get("warehouse_receipt")
        values = {
            "WAREHOUSE_RECEIPT_JSON": (
                json.dumps(receipt, ensure_ascii=False,
                           allow_nan=False) if receipt else None
            )
        }
    elif category == "phytosanitary_certificate":
        values = {
            "PHYTOSANITARY_NUMBER": str(fields.get("certificate_number") or "").strip()
        }
    elif category in ("bill_of_lading", "certificate_of_origin", "fumigation_certificate"):
        values = {
            field: str(
                recognized.get(field) or fields.get(
                    field) or fields.get(field.lower()) or ""
            ).strip()
            for field in WAYBILL_FIELDS if field != "BL_NUMBER"
        }
        if category == "certificate_of_origin":
            values["COO_NUMBER"] = str(fields.get(
                "certificate_number") or "").strip()
    else:
        # Other uploads can be linked without importing unrelated fields.
        values = {}
    insert = {
        "BL_NUMBER": number, "order_id": order_id, "product": order[0], "origin": order[1],
        "created_by_coo": category == "certificate_of_origin", **values,
    }
    updates = [f"{field} = COALESCE(NULLIF(excluded.{field}, ''), waybills.{field})" for field in values]
    updates.extend(["updated_at = CURRENT_TIMESTAMP", "updated_sequence = excluded.updated_sequence"])
    connection.execute(
        f"""INSERT INTO waybills
            ({', '.join(insert)}, updated_sequence)
            VALUES ({', '.join('?' for _ in insert)},
                    (SELECT COALESCE(MAX(updated_sequence), 0) + 1
                     FROM waybills WHERE order_id = ?))
            ON CONFLICT(BL_NUMBER) DO UPDATE SET {', '.join(updates)}""",
        (*insert.values(), order_id),
    )
    connection.execute(
        """INSERT INTO waybill_documents (related_document_id, BL_NUMBER)
           VALUES (?, ?) ON CONFLICT(related_document_id)
           DO UPDATE SET BL_NUMBER = excluded.BL_NUMBER""",
        (document_id, number),
    )


def backfill_origin_certificate_waybills(connection):
    connection.execute(
        """CREATE TABLE IF NOT EXISTS data_migrations (
            name TEXT PRIMARY KEY
        )"""
    )
    migration = "origin_certificate_voyage_invoice_v1"
    if connection.execute(
        "SELECT 1 FROM data_migrations WHERE name = ?", (migration,)
    ).fetchone():
        return 0
    rows = connection.execute(
        """SELECT d.id, d.user_id, d.order_id, d.recognized_text, d.analysis_json,
                  wd.BL_NUMBER
           FROM order_related_documents AS d
           LEFT JOIN waybill_documents AS wd ON wd.related_document_id = d.id
           WHERE d.category = 'certificate_of_origin' AND d.analysis_status = 'complete'
           ORDER BY d.created_at, d.id"""
    ).fetchall()
    updated = 0
    for document_id, user_id, order_id, recognized_text, raw_analysis, linked_number in rows:
        if recognized_text is None and raw_analysis:
            try:
                stored = json.loads(raw_analysis)
            except json.JSONDecodeError:
                logging.warning(
                    "Invalid stored analysis for document %s", document_id)
                continue
            recognized_text = stored.get(
                "text") if isinstance(stored, dict) else None
        if not recognized_text:
            continue
        parsed = pdf_analysis.analyze_shipping_document_text(recognized_text)
        if parsed["category"] != "certificate_of_origin":
            continue
        fields = parsed["fields"]
        number = fields.get("BL_NUMBER")
        selected = {
            field: fields[field]
            for field in ("VOYAGE_NUMBER", "COO_INOVICE_NUMBER", "COO_INVOICE_DATE")
            if fields.get(field)
        }
        if not number or not selected:
            continue
        if linked_number and linked_number != number:
            logging.warning(
                "Bill number conflicts with linked document %s", document_id)
            continue
        analysis = {
            "category": "certificate_of_origin",
            "fields": {"BL_NUMBER": number, **selected},
        }
        _merge_recognized_waybill(
            connection, user_id, order_id, document_id, analysis)
        if analysis.get("waybill_error"):
            logging.warning(
                "Could not backfill waybill for document %s", document_id)
            continue
        updated += 1
    connection.execute(
        "INSERT INTO data_migrations (name) VALUES (?)", (migration,))
    return updated


class WaybillBindingError(ValueError):
    pass


def bind_order_document(user_id, order_id, document_id, mode, number):
    number = number.strip()
    if mode not in ("existing", "create") or not number or any(ord(c) < 32 for c in number):
        raise ValueError("Invalid waybill selection")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT d.analysis_json, d.category, d.analysis_status, wd.BL_NUMBER
               FROM order_related_documents d JOIN orders o ON o.id = d.order_id
               LEFT JOIN waybill_documents wd ON wd.related_document_id = d.id
               WHERE d.id = ? AND d.order_id = ? AND d.user_id = ? AND o.user_id = ?""",
            (document_id, order_id, user_id, user_id),
        ).fetchone()
        if not row:
            return None
        raw, category, status, linked = row
        if linked or status != "complete" or not raw:
            raise WaybillBindingError("binding_unavailable")
        analysis = json.loads(raw)
        if category == "bill_of_lading" and analysis.get("validation", {}).get("status") != "needs_review":
            raise WaybillBindingError("binding_unavailable")
        if mode == "create" and connection.execute(
            "SELECT 1 FROM waybills WHERE BL_NUMBER = ?", (number,)
        ).fetchone():
            raise WaybillBindingError("number_taken")
        analysis["fields"] = {**(analysis.get("fields") or {}), "BL_NUMBER": number}
        if analysis.get("waybill") is not None:
            analysis["waybill"]["BL_NUMBER"] = number
        if "bl_number" in (analysis.get("warehouse_receipt") or {}):
            analysis["warehouse_receipt"]["bl_number"] = number
        _merge_recognized_waybill(
            connection, user_id, order_id, document_id, analysis, allow_create=mode == "create"
        )
        if analysis.get("waybill_error"):
            raise WaybillBindingError(analysis["waybill_error"])
        connection.execute(
            "UPDATE order_related_documents SET analysis_json = ? WHERE id = ?",
            (json.dumps(analysis, ensure_ascii=False, allow_nan=False), document_id),
        )
        return get_waybill(connection, number)


def upsert_waybill(user_id, order_id, related_document_id, fields):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        row = connection.execute(
            """SELECT wd.BL_NUMBER FROM waybill_documents AS wd
               JOIN order_related_documents AS d ON d.id = wd.related_document_id
               WHERE d.id = ? AND d.order_id = ? AND d.user_id = ?""",
            (related_document_id, order_id, user_id),
        ).fetchone()
    return update_waybill(user_id, order_id, row[0], fields) if row else None


def update_waybill(user_id, order_id, number, fields):
    if fields.keys() - set(WAYBILL_FIELDS):
        raise ValueError("Invalid waybill fields")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            """SELECT w.BL_NUMBER FROM waybills AS w
               JOIN orders AS o ON o.id = w.order_id
               WHERE w.BL_NUMBER = ? AND w.order_id = ? AND o.user_id = ?""",
            (number, order_id, user_id),
        ).fetchone()
        if not existing:
            return None
        new_number = str(fields.get("BL_NUMBER", number) or "").strip()
        if not new_number:
            raise ValueError("BL_NUMBER is required")
        if new_number != number and connection.execute(
            "SELECT 1 FROM waybills WHERE BL_NUMBER = ?", (new_number,)
        ).fetchone():
            raise ValueError("BL_NUMBER already exists")
        updates = {field: str(value or "").strip()
                   for field, value in fields.items()}
        updates["BL_NUMBER"] = new_number
        connection.execute(
            f"""UPDATE waybills SET {', '.join(f'{field} = ?' for field in updates)},
                updated_at = CURRENT_TIMESTAMP,
                updated_sequence = (SELECT COALESCE(MAX(updated_sequence), 0) + 1
                                    FROM waybills WHERE order_id = ?)
                WHERE BL_NUMBER = ?""",
            (*updates.values(), order_id, number),
        )
        if new_number != number:
            connection.execute(
                "UPDATE waybill_documents SET BL_NUMBER = ? WHERE BL_NUMBER = ?",
                (new_number, number),
            )
            connection.execute(
                "UPDATE sale_waybills SET BL_NUMBER = ? WHERE BL_NUMBER = ?",
                (new_number, number),
            )
            connection.execute(
                "UPDATE goods_transfers SET BL_NUMBER = ? WHERE BL_NUMBER = ? AND order_id = ?",
                (new_number, number, order_id),
            )
            connection.execute(
                "UPDATE goods_transfer_containers SET BL_NUMBER = ? WHERE BL_NUMBER = ? AND order_id = ?",
                (new_number, number, order_id),
            )
            connection.execute(
                "UPDATE sale_invoices SET BL_NUMBER = ? WHERE BL_NUMBER = ? AND order_id = ?",
                (new_number, number, order_id),
            )
            connection.execute(
                "UPDATE sale_invoice_containers SET BL_NUMBER = ? WHERE BL_NUMBER = ? AND order_id = ?",
                (new_number, number, order_id),
            )
        return get_waybill(connection, new_number)


def get_waybill(connection, number):
    row = connection.execute(
        f"""SELECT order_id, product, origin, {', '.join(WAYBILL_FIELDS)},
                   WAREHOUSE_RECEIPT_JSON, created_at, updated_at
           FROM waybills WHERE BL_NUMBER = ?""",
        (number,),
    ).fetchone()
    if row is None:
        return None
    result = dict(zip(
        (
            "order_id",
            "product",
            "origin",
            *WAYBILL_FIELDS,
            "WAREHOUSE_RECEIPT_JSON",
            "created_at",
            "updated_at",
        ),
        row,
    ))
    raw_receipt = result.pop("WAREHOUSE_RECEIPT_JSON")
    result["warehouse_receipt"] = json.loads(
        raw_receipt) if raw_receipt else None
    result["outbound_containers"] = [
        item[0] for item in connection.execute(
            "SELECT container_number FROM goods_transfer_containers WHERE order_id = ? AND BL_NUMBER = ?",
            (result["order_id"], number),
        )
    ]
    result["invoiced_containers"] = [
        item[0] for item in connection.execute(
            "SELECT container_number FROM sale_invoice_containers WHERE order_id = ? AND BL_NUMBER = ?",
            (result["order_id"], number),
        )
    ]
    result["related_document_ids"] = [
        item[0] for item in connection.execute(
            "SELECT related_document_id FROM waybill_documents WHERE BL_NUMBER = ? ORDER BY related_document_id",
            (number,),
        )
    ]
    result["related_document_id"] = next(
        iter(result["related_document_ids"]), None)
    return result


def list_waybills(user_id, order_id=None):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        conditions = ["o.user_id = ?"]
        parameters = [user_id]
        if order_id is not None:
            conditions.append("w.order_id = ?")
            parameters.append(order_id)
        rows = connection.execute(
            f"""SELECT w.BL_NUMBER
                FROM waybills AS w
                JOIN orders AS o ON o.id = w.order_id
                WHERE {' AND '.join(conditions)}
                ORDER BY w.created_at DESC, w.BL_NUMBER""",
            parameters,
        ).fetchall()
        return [get_waybill(connection, row[0]) for row in rows]


def order_progress_data(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN")
        order = connection.execute(
            "SELECT quantity_tons FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone()
        if order is None:
            return None
        waybills = connection.execute(
            "SELECT BL_NUMBER, BL_NET_WEIGHT, WEIGHT_UNIT, WAREHOUSE_RECEIPT_JSON "
            "FROM waybills WHERE order_id = ?",
            (order_id,),
        ).fetchall()
        documents = connection.execute(
            """SELECT d.category, d.analysis_status, d.recognized_text, wd.BL_NUMBER,
                      d.analysis_json
               FROM order_related_documents d
               LEFT JOIN waybill_documents wd ON wd.related_document_id = d.id
               WHERE d.order_id = ? AND d.user_id = ?""",
            (order_id, user_id),
        ).fetchall()
        sales = connection.execute(
            """SELECT sw.quantity, sw.quantity_unit
               FROM sale_waybills sw
               JOIN waybills w ON w.BL_NUMBER = sw.BL_NUMBER
               JOIN sales s ON s.id = sw.sale_id
               WHERE w.order_id = ? AND s.user_id = ?
               UNION ALL
               SELECT s.quantity, COALESCE(s.quantity_unit, s.price_unit)
               FROM sales s
               WHERE s.user_id = ?
                 AND (
                     EXISTS (
                         SELECT 1 FROM sale_orders so
                         WHERE so.sale_id = s.id AND so.order_id = ?
                     )
                     OR (
                         s.order_id = ?
                         AND NOT EXISTS (
                             SELECT 1 FROM sale_orders so2 WHERE so2.sale_id = s.id
                         )
                     )
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM sale_waybills allocated WHERE allocated.sale_id = s.id
                 )""",
            (order_id, user_id, user_id, order_id, order_id),
        ).fetchall()
        transfers = connection.execute(
            "SELECT net_weight_kg FROM goods_transfers WHERE order_id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchall()
    return order[0], waybills, documents, sales, transfers


def get_latest_waybill_pack_unit(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        row = connection.execute(
            """SELECT w.PACK_UNIT FROM waybills AS w
               JOIN orders AS o ON o.id = w.order_id
               WHERE o.user_id = ? AND w.order_id = ?
               ORDER BY w.updated_sequence DESC, w.updated_at DESC, w.rowid DESC
               LIMIT 1""",
            (user_id, order_id),
        ).fetchone()
    return row[0] if row else None


def create_order_related_document(
    user_id, order_id, filename, content_type, content, analysis=None
):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """INSERT INTO order_related_documents
               (order_id, user_id, filename, content_type, size_bytes,
                category, analysis_json, analysis_status, recognized_text, content)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                order_id,
                user_id,
                filename,
                content_type,
                len(content),
                analysis.get("category") if analysis else None,
                json.dumps(analysis, ensure_ascii=False, allow_nan=False)
                if analysis else None,
                "complete" if analysis else "pending",
                analysis.get("text") if analysis else None,
                sqlite3.Binary(content),
            ),
        )
        document_id = cursor.lastrowid
        row = connection.execute(
            """SELECT id, filename, content_type, size_bytes, category,
                      analysis_json, analysis_status, summary, recognized_text,
                      created_at
               FROM order_related_documents
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (document_id, user_id, order_id),
        ).fetchone()
    document = dict(zip(
        (
            "id",
            "filename",
            "content_type",
            "size_bytes",
            "category",
            "analysis_json",
            "analysis_status",
            "summary",
            "recognized_text",
            "created_at",
        ),
        row,
    ))
    raw_analysis = document.pop("analysis_json")
    document["analysis"] = json.loads(raw_analysis) if raw_analysis else None
    return document


def create_waybill_generated_documents(user_id, order_id, number, documents, category):
    if category not in {"commercial_invoice", "packing_list"}:
        raise ValueError("Invalid generated document category")
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        exists = connection.execute(
            """SELECT 1 FROM waybills AS w JOIN orders AS o ON o.id = w.order_id
               WHERE w.BL_NUMBER = ? AND w.order_id = ? AND o.user_id = ?""",
            (number, order_id, user_id),
        ).fetchone()
        if not exists:
            return False
        analysis = json.dumps({"category": category, "fields": {}})
        for filename, content in documents:
            cursor = connection.execute(
                """INSERT INTO order_related_documents
                   (order_id, user_id, filename, content_type, size_bytes, category,
                    analysis_json, analysis_status, content)
                   VALUES (?, ?, ?, 'application/pdf', ?, ?,
                           ?, 'complete', ?)""",
                (order_id, user_id, filename, len(content),
                 category, analysis, sqlite3.Binary(content)),
            )
            connection.execute(
                "INSERT INTO waybill_documents (related_document_id, BL_NUMBER) VALUES (?, ?)",
                (cursor.lastrowid, number),
            )
        return True


def update_order_related_analysis(document_id, user_id, order_id, analysis):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        exists = connection.execute(
            "SELECT 1 FROM order_related_documents WHERE id = ? AND user_id = ? AND order_id = ?",
            (document_id, user_id, order_id),
        ).fetchone()
        if not exists:
            return 0
        if analysis.get("validation", {}).get("status") != "needs_review":
            _merge_recognized_waybill(
                connection, user_id, order_id, document_id, analysis)
        else:
            _auto_create_reviewed_bill(
                connection, user_id, order_id, document_id, analysis)
        cursor = connection.execute(
            """UPDATE order_related_documents
               SET category = ?, analysis_json = ?, analysis_status = 'complete',
                   recognized_text = COALESCE(recognized_text, ?)
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (
                analysis.get("category"),
                json.dumps(analysis, ensure_ascii=False, allow_nan=False),
                analysis.get("text"),
                document_id,
                user_id,
                order_id,
            ),
        )
        return cursor.rowcount


def fail_order_related_analysis(document_id, user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE order_related_documents SET analysis_status = 'failed'
               WHERE id = ? AND user_id = ? AND order_id = ?
                 AND analysis_status = 'pending'""",
            (document_id, user_id, order_id),
        )
        return cursor.rowcount


def retry_order_related_analysis(document_id, user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE order_related_documents SET analysis_status = 'pending'
               WHERE id = ? AND user_id = ? AND order_id = ?
                 AND analysis_status = 'failed'""",
            (document_id, user_id, order_id),
        )
        if cursor.rowcount:
            return "pending"
        row = connection.execute(
            """SELECT analysis_status FROM order_related_documents
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (document_id, user_id, order_id),
        ).fetchone()
        return "not_failed" if row else "not_found"


def update_order_related_review(
    document_id, user_id, order_id, summary, recognized_text
):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE order_related_documents
               SET summary = ?, recognized_text = ?
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (summary, recognized_text, document_id, user_id, order_id),
        )
        return cursor.rowcount


def confirm_order_related_review(document_id, user_id, order_id, summary):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT d.analysis_json, d.analysis_status, wd.BL_NUMBER
               FROM order_related_documents d
               LEFT JOIN waybill_documents wd ON wd.related_document_id = d.id
               WHERE d.id = ? AND d.user_id = ? AND d.order_id = ?""",
            (document_id, user_id, order_id),
        ).fetchone()
        if not row:
            return 0
        raw, status, number = row
        if status != "complete" or not raw:
            raise ValueError("Document analysis is not complete")
        analysis = json.loads(raw)
        fields = _valid_review_fields(analysis)
        analysis["reviewed_fields"] = fields
        if number and (
            analysis.get("category") != "warehouse_manifest"
            or analysis.get("warehouse_receipt")
        ):
            safe_analysis = {
                "category": analysis.get("category"),
                "fields": {**fields, "BL_NUMBER": number},
            }
            if analysis.get("category") == "warehouse_manifest":
                safe_analysis["warehouse_receipt"] = analysis["warehouse_receipt"]
            _merge_recognized_waybill(
                connection, user_id, order_id, document_id, safe_analysis)
            if safe_analysis.get("waybill_error"):
                raise WaybillBindingError(safe_analysis["waybill_error"])
        connection.execute(
            """UPDATE order_related_documents SET summary = ?, analysis_json = ?
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (summary, json.dumps(analysis, ensure_ascii=False, allow_nan=False),
             document_id, user_id, order_id),
        )
        return 1


def list_goods_transfers(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT g.id, g.document_id, g.sale_id, g.BL_NUMBER, g.net_weight_kg,
                      d.filename, d.created_at, s.buyer_name, g.approved, g.approved_at
               FROM goods_transfers g
               JOIN order_related_documents d ON d.id = g.document_id
               JOIN sales s ON s.id = g.sale_id
               WHERE g.user_id = ? AND g.order_id = ?
               ORDER BY g.id DESC""",
            (user_id, order_id),
        ).fetchall()
        containers = connection.execute(
            """SELECT c.transfer_id, c.container_number
               FROM goods_transfer_containers c JOIN goods_transfers g ON g.id = c.transfer_id
               WHERE g.user_id = ? AND g.order_id = ? ORDER BY c.rowid""",
            (user_id, order_id),
        ).fetchall()
        by_transfer = {}
        for item in containers:
            by_transfer.setdefault(item["transfer_id"], []).append(
                item["container_number"])
        return [{**dict(row), "containers": by_transfer.get(row["id"], [])} for row in rows]


def list_sale_invoices(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT i.id, i.sale_id, i.buyer_name, i.BL_NUMBER, i.invoice_no,
                      i.payable_weight_kg, i.payable_amount, i.currency, i.created_at,
                      EXISTS (
                          SELECT 1
                          FROM sale_invoice_containers c
                          JOIN goods_transfer_containers gc ON
                              gc.order_id = c.order_id AND gc.BL_NUMBER = c.BL_NUMBER
                              AND gc.container_number = c.container_number
                          JOIN goods_transfers g ON g.id = gc.transfer_id
                          WHERE c.invoice_id = i.id AND g.approved = 1
                      ) AS approved
               FROM sale_invoices i
               WHERE i.user_id = ? AND i.order_id = ? ORDER BY i.id DESC""",
            (user_id, order_id),
        ).fetchall()
        containers = connection.execute(
            """SELECT c.invoice_id, c.container_number
               FROM sale_invoice_containers c JOIN sale_invoices i ON i.id = c.invoice_id
               WHERE i.user_id = ? AND i.order_id = ? ORDER BY c.rowid""",
            (user_id, order_id),
        ).fetchall()
        grouped = {}
        for item in containers:
            grouped.setdefault(item["invoice_id"], []).append(
                item["container_number"])
        return [{**dict(row), "containers": grouped.get(row["id"], [])} for row in rows]


def get_sale_invoice_file(user_id, order_id, invoice_id, kind):
    column = {"invoice": "invoice_pdf", "packing-list": "packing_pdf"}[kind]
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            f"SELECT invoice_no, {column} FROM sale_invoices WHERE id = ? AND order_id = ? AND user_id = ?",
            (invoice_id, order_id, user_id),
        ).fetchone()


def delete_sale_invoice(user_id, order_id, invoice_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        exists = connection.execute(
            """SELECT 1 FROM sale_invoices i
               WHERE i.id = ? AND i.order_id = ? AND i.user_id = ?
                 AND NOT EXISTS (
                     SELECT 1
                     FROM goods_transfers g
                     JOIN goods_transfer_containers gc ON gc.transfer_id = g.id
                     JOIN sale_invoice_containers ic ON
                         ic.container_number = gc.container_number
                         AND ic.order_id = gc.order_id
                         AND ic.BL_NUMBER = gc.BL_NUMBER
                     WHERE g.approved = 1 AND ic.invoice_id = i.id
                 )""",
            (invoice_id, order_id, user_id),
        ).fetchone()
        if not exists:
            return 0
        connection.execute(
            "DELETE FROM sale_invoice_containers WHERE invoice_id = ?", (invoice_id,))
        connection.execute(
            "DELETE FROM sale_invoices WHERE id = ? AND order_id = ? AND user_id = ?",
            (invoice_id, order_id, user_id),
        )
        return 1


def delete_goods_transfers(connection, user_id, order_id, sale_id=None, document_id=None):
    conditions = ["user_id = ?", "order_id = ?"]
    params = [user_id, order_id]
    if sale_id is not None:
        conditions.append("sale_id = ?")
        params.append(sale_id)
    if document_id is not None:
        conditions.append("document_id = ?")
        params.append(document_id)
    rows = connection.execute(
        f"""SELECT id, document_id FROM goods_transfers
            WHERE {' AND '.join(conditions)} AND approved = 0""",
        params,
    ).fetchall()
    for transfer_id, related_id in rows:
        connection.execute(
            "DELETE FROM goods_transfer_containers WHERE transfer_id = ?", (transfer_id,))
        connection.execute(
            "DELETE FROM goods_transfers WHERE id = ?", (transfer_id,))
        connection.execute(
            "DELETE FROM waybill_documents WHERE related_document_id = ?", (related_id,))
        connection.execute(
            "DELETE FROM order_related_documents WHERE id = ? AND user_id = ? AND order_id = ?",
            (related_id, user_id, order_id),
        )
    return len(rows)


def _delete_unused_waybill(connection, user_id, order_id, number):
    return connection.execute(
        """DELETE FROM waybills
           WHERE BL_NUMBER = ? AND order_id = ?
             AND EXISTS (SELECT 1 FROM orders WHERE id = waybills.order_id AND user_id = ?)
             AND WAREHOUSE_RECEIPT_JSON IS NULL
             AND NOT EXISTS (SELECT 1 FROM waybill_documents WHERE BL_NUMBER = waybills.BL_NUMBER)
             AND NOT EXISTS (SELECT 1 FROM sale_waybills WHERE BL_NUMBER = waybills.BL_NUMBER)
             AND NOT EXISTS (SELECT 1 FROM goods_transfers WHERE BL_NUMBER = waybills.BL_NUMBER)
             AND NOT EXISTS (SELECT 1 FROM sale_invoices WHERE BL_NUMBER = waybills.BL_NUMBER)""",
        (number, order_id, user_id),
    ).rowcount


def delete_waybill(user_id, order_id, number):
    from business_managers.sale_manager import remove_waybill_allocations

    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute(
            """SELECT 1 FROM waybills w JOIN orders o ON o.id = w.order_id
               WHERE w.BL_NUMBER = ? AND w.order_id = ? AND o.user_id = ?""",
            (number, order_id, user_id),
        ).fetchone():
            return None
        if connection.execute(
            """SELECT 1 FROM goods_transfers WHERE BL_NUMBER = ?
               UNION ALL SELECT 1 FROM sale_invoices WHERE BL_NUMBER = ?""",
            (number, number),
        ).fetchone():
            return 0
        remove_waybill_allocations(connection, user_id, order_id, number)
        connection.execute(
            """DELETE FROM order_related_documents
               WHERE user_id = ? AND order_id = ? AND id IN (
                   SELECT related_document_id FROM waybill_documents WHERE BL_NUMBER = ?
               )""",
            (user_id, order_id, number),
        )
        connection.execute("DELETE FROM waybill_documents WHERE BL_NUMBER = ?", (number,))
        return connection.execute(
            "DELETE FROM waybills WHERE order_id = ? AND BL_NUMBER = ?", (order_id, number)
        ).rowcount


def delete_order_related_document(user_id, order_id, document_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            """SELECT 1 FROM goods_transfers
               WHERE document_id = ? AND order_id = ? AND user_id = ? AND approved = 1""",
            (document_id, order_id, user_id),
        ).fetchone():
            return 0
        if delete_goods_transfers(connection, user_id, order_id, document_id=document_id):
            return 1
        coo_waybill = connection.execute(
            """SELECT w.BL_NUMBER FROM order_related_documents d
               JOIN waybill_documents wd ON wd.related_document_id = d.id
               JOIN waybills w ON w.BL_NUMBER = wd.BL_NUMBER AND w.order_id = d.order_id
               WHERE d.id = ? AND d.order_id = ? AND d.user_id = ?
                 AND d.category = 'certificate_of_origin' AND w.created_by_coo = 1""",
            (document_id, order_id, user_id),
        ).fetchone()
        connection.execute(
            """DELETE FROM waybill_documents WHERE related_document_id IN (
                   SELECT id FROM order_related_documents
                   WHERE id = ? AND order_id = ? AND user_id = ?
               )""",
            (document_id, order_id, user_id),
        )
        cursor = connection.execute(
            """DELETE FROM order_related_documents
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (document_id, user_id, order_id),
        )
        if cursor.rowcount and coo_waybill:
            _delete_unused_waybill(connection, user_id, order_id, coo_waybill[0])
        return cursor.rowcount


def get_order_related_document_bytes(user_id, order_id, document_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content_type, content, category
               FROM order_related_documents
               WHERE id = ? AND user_id = ? AND order_id = ?
                 AND analysis_status = 'pending'""",
            (document_id, user_id, order_id),
        ).fetchone()


def prepare_origin_certificate_reanalysis():
    migration = "coo_parser_reanalysis_v1"
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute(
            "SELECT 1 FROM data_migrations WHERE name = ?", (migration,)
        ).fetchone():
            connection.execute(
                """UPDATE order_related_documents SET analysis_status = 'pending'
                   WHERE category = 'certificate_of_origin'
                     AND analysis_status IN ('complete', 'failed')"""
            )
            connection.execute(
                "INSERT INTO data_migrations (name) VALUES (?)", (migration,))
        return connection.execute(
            """SELECT user_id, order_id, id FROM order_related_documents
               WHERE analysis_status = 'pending' ORDER BY id"""
        ).fetchall()


def get_order_related_document(user_id, order_id, document_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content_type, content
               FROM order_related_documents
               WHERE id = ? AND user_id = ? AND order_id = ?""",
            (document_id, user_id, order_id),
        ).fetchone()


def get_order_document(user_id, order_id, document_type):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content_type, content
               FROM order_documents
               WHERE user_id = ? AND order_id = ? AND document_type = ?""",
            (user_id, order_id, document_type),
        ).fetchone()


def create_order_document(
    user_id, order_id, document_type, filename, content_type, content
):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """INSERT OR IGNORE INTO order_documents
               (user_id, order_id, document_type, filename, content_type, size_bytes, content)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id,
                order_id,
                document_type,
                filename,
                content_type,
                len(content),
                content,
            ),
        )
        row = connection.execute(
            """SELECT id, document_type, filename, content_type, size_bytes, created_at
               FROM order_documents
               WHERE user_id = ? AND order_id = ? AND document_type = ?""",
            (user_id, order_id, document_type),
        ).fetchone()
    return dict(zip(
        ("id", "document_type", "filename",
         "content_type", "size_bytes", "created_at"),
        row,
    ))


def create_order_documents(user_id, order_id, documents):
    stored = []
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        for document_type, filename, content_type, content in documents:
            connection.execute(
                """INSERT OR IGNORE INTO order_documents
                   (user_id, order_id, document_type, filename, content_type,
                    size_bytes, content)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    order_id,
                    document_type,
                    filename,
                    content_type,
                    len(content),
                    content,
                ),
            )
        rows = connection.execute(
            """SELECT id, document_type, filename, content_type, size_bytes, created_at
               FROM order_documents
               WHERE user_id = ? AND order_id = ?""",
            (user_id, order_id),
        ).fetchall()
        stored = [
            dict(zip(
                ("id", "document_type", "filename",
                 "content_type", "size_bytes", "created_at"),
                row,
            ))
            for row in rows
        ]
    return stored


def create_order(user_id, product, supplier_id, intermediary_id, quotation_id, quotation,
                 benchmark_source, delivery_date, pricing_inputs, pricing_result,
                 quantity_tons, supplier_price, quote_basis, package_unit, mail_attachment_id=None):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if mail_attachment_id is not None:
            from business_managers import mail_attachments
            attachment = mail_attachments.require_attachment(connection, user_id, mail_attachment_id)
            existing_order = mail_attachments.linked_order(connection, attachment, user_id)
            if existing_order is not None:
                return existing_order
        quote_config = quotation_manager.quotation_config(product)
        if quote_config is None:
            raise ValueError("Invalid product")
        allowed = {
            column for column, _header, _kind in quote_config["columns"]
        } | {"quotation_date", "source_filename", "source_sheet_name"}
        if quotation.keys() != allowed:
            raise ValueError("Invalid order quotation fields")
        for party_id in (supplier_id, intermediary_id):
            if party_id is not None and not connection.execute(
                "SELECT 1 FROM suppliers WHERE id = ? AND user_id = ?",
                (party_id, user_id),
            ).fetchone():
                raise ValueError("Supplier not found")
        if supplier_id == intermediary_id:
            raise ValueError("Supplier and intermediary must differ")
        if quotation_id is not None:
            quote_columns = tuple(quotation)
            row = connection.execute(
                f"SELECT {', '.join(quote_columns)} FROM {quote_config['table']} WHERE row_number = ?",
                (quotation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Quotation not found")
            if connection.execute(
                """SELECT 1 FROM orders
                   WHERE source_quotation_id = ? AND source_quotation_product = ?""",
                (quotation_id, product),
            ).fetchone():
                raise QuotationAlreadyOrdered("Quotation already ordered")
            submitted_date = quotation["quotation_date"]
            quotation = dict(zip(quote_columns, row))
            quotation["quotation_date"] = quotation["quotation_date"] or submitted_date
            quotation_manager.validate_fields(
                {"quotation_date": quotation["quotation_date"]})
            weight = next(
                (quotation[name] for name in ("net_weight_tons", "standard_weight_tons")
                 if isinstance(quotation[name], (int, float)) and quotation[name] > 0),
                None,
            )
            if weight is not None and quantity_tons != weight:
                raise ValueError("Quantity must match quotation weight")
        else:
            quotation["net_weight_tons"] = quantity_tons
            quote_columns = tuple(quotation)
            cursor = connection.execute(
                f"INSERT INTO {quote_config['table']} ({', '.join(quote_columns)}, owner_user_id) "
                f"VALUES ({', '.join('?' for _ in quote_columns)}, ?)",
                (*quotation.values(), user_id),
            )
            quotation_id = cursor.lastrowid
        columns = (
            "user_id", "source_quotation_id", "source_quotation_product",
            *quotation.keys(), "benchmark_source", "delivery_date",
            "supplier_id", "intermediary_id", "pricing_inputs", "pricing_result", "quantity_tons",
            "supplier_price_usd_per_ton", "supplier_quote_basis", "package_unit",
        )
        cursor = connection.execute(
            f"INSERT INTO orders ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            (
                user_id, quotation_id, product, *
                quotation.values(), benchmark_source, delivery_date,
                supplier_id, intermediary_id, pricing_inputs, pricing_result, quantity_tons,
                supplier_price, quote_basis, package_unit,
            ),
        )
        order_id = cursor.lastrowid
        if mail_attachment_id is not None:
            mail_attachments.link_in_transaction(
                connection, user_id, mail_attachment_id, order_id, new_order=True
            )
        return order_id


def update_order(user_id, order_id, product, supplier_id, intermediary_id, quotation,
                 benchmark_source, delivery_date, pricing_inputs, pricing_result,
                 quantity_tons, supplier_price, quote_basis, package_unit):
    columns = (
        "source_quotation_product", *
        quotation.keys(), "benchmark_source", "delivery_date", "supplier_id", "intermediary_id", "pricing_inputs",
        "pricing_result", "quantity_tons", "supplier_price_usd_per_ton", "supplier_quote_basis", "package_unit",
    )
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            f"UPDATE orders SET {', '.join(f'{column} = ?' for column in columns)} "
            "WHERE id = ? AND user_id = ?",
            (product, *quotation.values(), benchmark_source, delivery_date, supplier_id, intermediary_id, pricing_inputs,
             pricing_result, quantity_tons, supplier_price, quote_basis, package_unit, order_id, user_id),
        )
        purchase_contract_deleted = 0
        if cursor.rowcount:
            connection.execute(
                """UPDATE waybills
                   SET product = ?, origin = ?
                   WHERE order_id = ?""",
                (quotation.get("product"), quotation.get("origin"), order_id),
            )
            deletion = connection.execute(
                """DELETE FROM order_documents
                   WHERE order_id = ? AND user_id = ?
                     AND document_type IN (
                        'purchase_contract',
                        'supplier_intermediary_contract',
                        'intermediary_user_contract'
                     )""",
                (order_id, user_id),
            )
            purchase_contract_deleted = deletion.rowcount
        return {
            "updated": cursor.rowcount,
            "purchase_contract_deleted": purchase_contract_deleted,
        }


def delete_order(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "DELETE FROM orders WHERE id = ? AND user_id = ?", (
                order_id, user_id)
        )
        if cursor.rowcount:
            delete_goods_transfers(connection, user_id, order_id)
            connection.execute(
                "DELETE FROM sale_invoice_containers WHERE order_id = ?", (order_id,))
            connection.execute(
                "DELETE FROM sale_invoices WHERE order_id = ? AND user_id = ?", (order_id, user_id))
            connection.execute(
                """DELETE FROM sale_waybills
                   WHERE BL_NUMBER IN (
                       SELECT BL_NUMBER FROM waybills WHERE order_id = ?
                   )""",
                (order_id,),
            )
            connection.execute(
                "DELETE FROM sale_orders WHERE order_id = ?",
                (order_id,),
            )
            surviving = connection.execute(
                """SELECT so.sale_id, MIN(so.order_id)
                   FROM sale_orders so JOIN sales s ON s.id = so.sale_id
                   WHERE s.user_id = ? GROUP BY so.sale_id""",
                (user_id,),
            ).fetchall()
            for sale_id, anchor_order_id in surviving:
                connection.execute(
                    "UPDATE sales SET order_id = ? WHERE id = ?",
                    (anchor_order_id, sale_id),
                )
            connection.execute(
                """DELETE FROM sales WHERE user_id = ?
                   AND order_id = ?
                   AND NOT EXISTS (
                       SELECT 1 FROM sale_orders so WHERE so.sale_id = sales.id
                   )""",
                (user_id, order_id),
            )
            connection.execute(
                """DELETE FROM waybill_documents WHERE BL_NUMBER IN (
                       SELECT BL_NUMBER FROM waybills WHERE order_id = ?
                   )""",
                (order_id,),
            )
            connection.execute(
                "DELETE FROM order_documents WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            )
            connection.execute(
                "DELETE FROM order_related_documents "
                "WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            )
            connection.execute(
                "DELETE FROM waybills WHERE order_id = ?",
                (order_id,),
            )
        return cursor.rowcount


class QuotationAlreadyOrdered(ValueError):
    pass


def create_upload(user_id, filename, content_type, file_bytes):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """INSERT INTO uploads (user_id, filename, content_type, size_bytes, content)
               VALUES (?, ?, ?, ?, ?)""",
            (
                user_id,
                filename,
                content_type,
                len(file_bytes),
                sqlite3.Binary(file_bytes),
            ),
        )
        upload_id = cursor.lastrowid
        uploaded_at = connection.execute(
            "SELECT uploaded_at FROM uploads WHERE id = ?", (upload_id,)
        ).fetchone()[0]
        return upload_id, uploaded_at


def get_upload_content(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content_type, content FROM uploads
               WHERE id = ? AND user_id = ?""",
            (upload_id, user_id),
        ).fetchone()


def get_upload_for_ai(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content FROM uploads
               WHERE id = ? AND user_id = ?""",
            (upload_id, user_id),
        ).fetchone()


def save_ai_analysis(upload_id, user_id, analysis, model, analyzed_at):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE uploads
               SET ai_analysis = ?, ai_model = ?, ai_analyzed_at = ?
               WHERE id = ? AND user_id = ?""",
            (analysis, model, analyzed_at, upload_id, user_id),
        )
        return cursor.rowcount


def list_uploads(user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT id, filename, content_type, size_bytes, uploaded_at
               FROM uploads WHERE user_id = ?
               ORDER BY uploaded_at DESC, id DESC""",
            (user_id,),
        ).fetchall()


def get_upload_details(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT filename, content_type, size_bytes, uploaded_at, content,
                      ai_analysis, ai_model, ai_analyzed_at
               FROM uploads WHERE id = ? AND user_id = ?""",
            (upload_id, user_id),
        ).fetchone()


def import_uploaded_cotton_quotations(upload_id, filename, file_bytes):
    match = excel_analysis.extract_cotton_quotation_rows(file_bytes)
    if match is None:
        return None
    sheet_name, records = match
    table = excel_analysis.COTTON_QUOTATION_SHEETS[0]["table"]
    columns = tuple(
        column
        for column, _header, _column_type
        in excel_analysis.COTTON_QUOTATION_SHEETS[0]["columns"]
    )
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        existing_count = connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE source_upload_id = ?",
            (upload_id,),
        ).fetchone()[0]
        if existing_count:
            return {
                "rows_found": len(records),
                "rows_inserted": 0,
                "already_imported": True,
            }

        upload = connection.execute(
            "SELECT date(uploaded_at) FROM uploads WHERE id = ?", (upload_id,)
        ).fetchone()
        if upload is None or upload[0] is None:
            raise sqlite3.IntegrityError("Upload date is missing or invalid")
        quotation_date = upload[0]
        first_row_number = connection.execute(
            f"SELECT COALESCE(MAX(row_number), 0) + 1 FROM {table}"
        ).fetchone()[0]
        stored_columns = (
            "row_number",
            *columns,
            "quotation_date",
            "source_upload_id",
            "source_sheet_name",
            "source_row_number",
            "source_filename",
        )
        placeholders = ", ".join("?" for _ in stored_columns)
        insert_sql = (
            f"INSERT INTO {table} ({', '.join(stored_columns)}) "
            f"VALUES ({placeholders})"
        )
        connection.executemany(
            insert_sql,
            [
                (
                    first_row_number + index,
                    *(values[column] for column in columns),
                    quotation_date,
                    upload_id,
                    sheet_name,
                    source_row_number,
                    filename,
                )
                for index, (source_row_number, values) in enumerate(records)
            ],
        )
    return {
        "rows_found": len(records),
        "rows_inserted": len(records),
        "already_imported": False,
    }


def delete_upload(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "DELETE FROM uploads WHERE id = ? AND user_id = ?",
            (upload_id, user_id),
        )
        return cursor.rowcount
    
def initialize_receipts(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            order_id INTEGER NOT NULL,
            receipt_date DATE NOT NULL,
            source_upload_id INTEGER NOT NULL,
            source_filename TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT NOT NULL,
            payer TEXT NOT NULL,
            payee TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (source_upload_id) REFERENCES uploads(id) ON DELETE CASCADE
        )
        """
    )
    receipt_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(receipts)")
    }
    if "sale_id" not in receipt_columns:
        connection.execute("ALTER TABLE receipts ADD COLUMN sale_id INTEGER")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sale_receipt_uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            source_upload_id INTEGER NOT NULL,
            source_filename TEXT NOT NULL,
            analysis_status TEXT NOT NULL DEFAULT 'pending',
            analysis_json TEXT,
            recognized_text TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    
def create_receipt( user_id, receipt_date, source_upload_id, source_filename, amount, currency, payer, payee, order_id):
    
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
        """
        INSERT INTO receipts (
            receipt_date,
            source_upload_id,
            source_filename,
            amount,
            currency,
            payer,
            payee,
            order_id,
            user_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (receipt_date, source_upload_id, source_filename, amount, currency, payer, payee, order_id, user_id)
    )
def update_receipt( user_id, receipt_id, receipt_date, source_upload_id, source_filename, amount, currency, payer, payee, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
        """
        UPDATE receipts
        SET
            user_id = ?,
            receipt_date = ?,
            source_upload_id = ?,
            source_filename = ?,
            amount = ?,
            currency = ?,
            payer = ?,
            payee = ?,
            order_id = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (user_id, receipt_date, source_upload_id, source_filename, amount, currency, payer, payee, order_id, receipt_id)
    )    

def delete_receipt( user_id, receipt_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            "DELETE FROM receipts WHERE id = ? AND user_id = ?",
            (receipt_id, user_id)
        )
def get_receipt( user_id, receipt_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "SELECT * FROM receipts WHERE id = ? AND user_id = ?",
            (receipt_id, user_id)
        )
        return cursor.fetchone()

def list_receipts( user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "SELECT * FROM receipts WHERE user_id = ?",
            (user_id,)
        )
        return cursor.fetchall()


def create_sale_receipt(
    user_id, sale_id, filename, content_type, content, receipt
):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        sale = connection.execute(
            """SELECT s.user_id, COALESCE(MIN(so.order_id), s.order_id, 0) AS order_id
               FROM sales s LEFT JOIN sale_orders so ON so.sale_id = s.id
               WHERE s.id = ? AND s.user_id = ?
               GROUP BY s.id""",
            (sale_id, user_id),
        ).fetchone()
        if sale is None:
            return None
        cursor = connection.execute(
            """INSERT INTO uploads (user_id, filename, content_type, size_bytes, content)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, filename, content_type, len(content), sqlite3.Binary(content)),
        )
        upload_id = cursor.lastrowid
        cursor = connection.execute(
            """INSERT INTO receipts
               (user_id, order_id, sale_id, receipt_date, source_upload_id,
                source_filename, amount, currency, payer, payee)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, sale[1], sale_id, receipt["receipt_date"], upload_id,
                filename, receipt["amount"], receipt["currency"],
                receipt["payer"], receipt["payee"],
            ),
        )
        return {
            "id": cursor.lastrowid,
            "sale_id": sale_id,
            "source_upload_id": upload_id,
            "source_filename": filename,
            **receipt,
        }


def create_sale_receipt_upload(user_id, sale_id, filename, content_type, content):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute(
            "SELECT 1 FROM sales WHERE id = ? AND user_id = ?",
            (sale_id, user_id),
        ).fetchone():
            return None
        cursor = connection.execute(
            """INSERT INTO uploads (user_id, filename, content_type, size_bytes, content)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, filename, content_type, len(content), sqlite3.Binary(content)),
        )
        upload_id = cursor.lastrowid
        cursor = connection.execute(
            """INSERT INTO sale_receipt_uploads
               (sale_id, user_id, source_upload_id, source_filename)
               VALUES (?, ?, ?, ?)""",
            (sale_id, user_id, upload_id, filename),
        )
        return {
            "id": cursor.lastrowid,
            "sale_id": sale_id,
            "source_upload_id": upload_id,
            "source_filename": filename,
            "analysis_status": "pending",
            "analysis": None,
            "recognized_text": None,
        }


def get_sale_receipt_upload(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """SELECT r.*, u.content
               FROM sale_receipt_uploads r
               JOIN uploads u ON u.id = r.source_upload_id
               WHERE r.id = ? AND r.user_id = ?""",
            (upload_id, user_id),
        ).fetchone()


def complete_sale_receipt_analysis(upload_id, user_id, analysis):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE sale_receipt_uploads
               SET analysis_status = 'complete', analysis_json = ?, recognized_text = ?
               WHERE id = ? AND user_id = ? AND analysis_status = 'pending'""",
            (
                json.dumps(analysis, ensure_ascii=False, allow_nan=False),
                analysis.get("recognized_text"),
                upload_id,
                user_id,
            ),
        )
        return cursor.rowcount


_FINANCIAL_UPLOADS = {
    "receipts": ("sale_receipt_uploads", "sale_id"),
    "payments": ("order_payment_uploads", "order_id"),
}


def purge_abandoned_financial_uploads():
    # A crashed browser may never send the pagehide cancellation.
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        for table, _ in _FINANCIAL_UPLOADS.values():
            rows = connection.execute(
                f"""DELETE FROM {table}
                    WHERE analysis_status = 'failed'
                       OR (analysis_status IN ('pending', 'complete')
                           AND created_at < datetime('now', '-1 day'))
                    RETURNING source_upload_id, user_id"""
            ).fetchall()
            connection.executemany("DELETE FROM uploads WHERE id = ? AND user_id = ?", rows)


def discard_financial_upload(kind, user_id, parent_id, upload_id):
    table, parent = _FINANCIAL_UPLOADS[kind]
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            f"""DELETE FROM {table}
                WHERE id = ? AND user_id = ? AND {parent} = ?
                  AND analysis_status IN ('pending', 'complete', 'failed')
                RETURNING source_upload_id""",
            (upload_id, user_id, parent_id),
        ).fetchone()
        if row is None:
            return False
        connection.execute("DELETE FROM uploads WHERE id = ? AND user_id = ?", (row[0], user_id))
        return True


def confirm_sale_receipt(user_id, sale_id, upload_id, receipt):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        upload = connection.execute(
            """SELECT source_upload_id, source_filename, analysis_status
               FROM sale_receipt_uploads
               WHERE id = ? AND sale_id = ? AND user_id = ?""",
            (upload_id, sale_id, user_id),
        ).fetchone()
        if upload is None or upload[2] != "complete":
            return None
        sale_order = connection.execute(
            """SELECT COALESCE(MIN(so.order_id), s.order_id, 0)
               FROM sales s LEFT JOIN sale_orders so ON so.sale_id = s.id
               WHERE s.id = ? AND s.user_id = ? GROUP BY s.id""",
            (sale_id, user_id),
        ).fetchone()
        if sale_order is None:
            return None
        cursor = connection.execute(
            """INSERT INTO receipts
               (user_id, order_id, sale_id, receipt_date, source_upload_id,
                source_filename, amount, currency, payer, payee)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, sale_order[0], sale_id, receipt["receipt_date"],
                upload[0], upload[1], receipt["amount"], receipt["currency"],
                receipt["payer"], receipt["payee"],
            ),
        )
        connection.execute(
            "UPDATE sale_receipt_uploads SET analysis_status = 'saved' WHERE id = ?",
            (upload_id,),
        )
        return cursor.lastrowid


def list_sale_receipts(user_id, sale_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        sale = connection.execute(
            "SELECT 1 FROM sales WHERE id = ? AND user_id = ?",
            (sale_id, user_id),
        ).fetchone()
        if sale is None:
            return None
        rows = connection.execute(
            """SELECT id, sale_id, receipt_date, source_upload_id, source_filename,
                      amount, currency, payer, payee, created_at
               FROM receipts WHERE sale_id = ? AND user_id = ?
               ORDER BY id DESC""",
            (sale_id, user_id),
        ).fetchall()
        uploads = connection.execute(
            """SELECT id, sale_id, source_upload_id, source_filename,
                      analysis_status, analysis_json, recognized_text, created_at
               FROM sale_receipt_uploads
               WHERE sale_id = ? AND user_id = ? ORDER BY id DESC""",
            (sale_id, user_id),
        ).fetchall()
        return {
            "receipts": [dict(row) for row in rows],
            "uploads": [
                {
                    **dict(row),
                    "analysis": json.loads(row["analysis_json"])
                    if row["analysis_json"] else None,
                }
                for row in uploads
            ],
        }
    
def initialize_payments(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            sale_id INTEGER NOT NULL,
            payment_date DATE NOT NULL,
            source_upload_id INTEGER NOT NULL,
            source_filename TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT NOT NULL,
            exchange_rate REAL,
            payee TEXT NOT NULL,
            payer TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP           
        )
        """
    )
    payment_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(payments)")
    }
    if "exchange_rate" not in payment_columns:
        connection.execute("ALTER TABLE payments ADD COLUMN exchange_rate REAL")
    if "order_id" not in payment_columns:
        connection.execute("ALTER TABLE payments ADD COLUMN order_id INTEGER")
    connection.execute(
        """UPDATE payments SET exchange_rate = 1
           WHERE order_id IS NOT NULL AND currency = 'USD'
             AND exchange_rate IS NULL"""
    )
    order_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(orders)")
    }
    pending_cny_rates = []
    if "pricing_inputs" in order_columns:
        pending_cny_rates = connection.execute(
            """SELECT payments.id, orders.pricing_inputs
               FROM payments JOIN orders ON orders.id = payments.order_id
               WHERE payments.currency = 'CNY'
                 AND payments.exchange_rate IS NULL"""
        ).fetchall()
    for payment_id, pricing_inputs in pending_cny_rates:
        try:
            rate = Decimal(str(json.loads(pricing_inputs).get("fx_cny_per_usd", "")))
        except (InvalidOperation, json.JSONDecodeError, AttributeError, TypeError):
            continue
        if rate.is_finite() and rate > 0:
            connection.execute(
                "UPDATE payments SET exchange_rate = ? WHERE id = ?",
                (format(rate, "f"), payment_id),
            )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS order_payment_uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            source_upload_id INTEGER NOT NULL,
            source_filename TEXT NOT NULL,
            analysis_status TEXT NOT NULL DEFAULT 'pending',
            analysis_json TEXT,
            recognized_text TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )


def create_order_payment_upload(user_id, order_id, filename, content_type, content):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute(
            "SELECT 1 FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone():
            return None
        upload_id = connection.execute(
            """INSERT INTO uploads (user_id, filename, content_type, size_bytes, content)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, filename, content_type, len(content), sqlite3.Binary(content)),
        ).lastrowid
        upload_record_id = connection.execute(
            """INSERT INTO order_payment_uploads
               (order_id, user_id, source_upload_id, source_filename)
               VALUES (?, ?, ?, ?)""",
            (order_id, user_id, upload_id, filename),
        ).lastrowid
        return {
            "id": upload_record_id, "order_id": order_id,
            "source_upload_id": upload_id, "source_filename": filename,
            "analysis_status": "pending", "analysis": None,
            "recognized_text": None,
        }


def get_order_payment_upload(upload_id, user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """SELECT p.*, u.content
               FROM order_payment_uploads p
               JOIN uploads u ON u.id = p.source_upload_id
               WHERE p.id = ? AND p.user_id = ?""",
            (upload_id, user_id),
        ).fetchone()


def complete_order_payment_analysis(upload_id, user_id, analysis):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        return connection.execute(
            """UPDATE order_payment_uploads
               SET analysis_status = 'complete', analysis_json = ?, recognized_text = ?
               WHERE id = ? AND user_id = ? AND analysis_status = 'pending'""",
            (
                json.dumps(analysis, ensure_ascii=False, allow_nan=False),
                analysis.get("recognized_text"), upload_id, user_id,
            ),
        ).rowcount


def confirm_order_payment(user_id, order_id, upload_id, payment):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        upload = connection.execute(
            """SELECT source_upload_id, source_filename, analysis_status
               FROM order_payment_uploads
               WHERE id = ? AND order_id = ? AND user_id = ?""",
            (upload_id, order_id, user_id),
        ).fetchone()
        if upload is None or upload[2] != "complete":
            return None
        cursor = connection.execute(
            """INSERT INTO payments
               (user_id, order_id, sale_id, payment_date, source_upload_id,
                source_filename, amount, currency, exchange_rate, payee, payer)
               VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, order_id, payment["receipt_date"],
                upload[0], upload[1], payment["amount"],
                payment["currency"], payment["exchange_rate"],
                payment["payee"], payment["payer"],
            ),
        )
        connection.execute(
            "UPDATE order_payment_uploads SET analysis_status = 'saved' WHERE id = ?",
            (upload_id,),
        )
        return cursor.lastrowid


def list_order_payments(user_id, order_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        if not connection.execute(
            "SELECT 1 FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone():
            return None
        payments = connection.execute(
            """SELECT id, order_id, payment_date, source_upload_id, source_filename,
                      amount, currency, exchange_rate, payer, payee, created_at
               FROM payments WHERE order_id = ? AND user_id = ? ORDER BY id DESC""",
            (order_id, user_id),
        ).fetchall()
        uploads = connection.execute(
            """SELECT id, order_id, source_upload_id, source_filename,
                      analysis_status, analysis_json, recognized_text, created_at
               FROM order_payment_uploads
               WHERE order_id = ? AND user_id = ? ORDER BY id DESC""",
            (order_id, user_id),
        ).fetchall()
        return {
            "payments": [dict(row) for row in payments],
            "uploads": [
                {
                    **dict(row),
                    "analysis": json.loads(row["analysis_json"])
                    if row["analysis_json"] else None,
                }
                for row in uploads
            ],
        }
def create_payment(user_id, sale_id, payment_date, source_upload_id, source_filename, amount, currency, payee, payer):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            """
            INSERT INTO payments (
                sale_id,
                payment_date,
                source_upload_id,
                source_filename,
                amount,
                currency,
                payee,
                payer,
                user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sale_id, payment_date, source_upload_id, source_filename, amount, currency, payee, payer, user_id)
        )
   
def update_payment(user_id, payment_id, sale_id, payment_date, source_upload_id, source_filename, amount, currency, payee, payer):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
        """
        UPDATE payments
        SET
            user_id = ?,
            sale_id = ?,
            payment_date = ?,
            source_upload_id = ?,
            source_filename = ?,
            amount = ?,
            currency = ?,
            payee = ?,
            payer = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (user_id, sale_id, payment_date, source_upload_id, source_filename, amount, currency, payee, payer, payment_id)
    )
def delete_payment(user_id, payment_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            "DELETE FROM payments WHERE id = ? AND user_id = ?",
            (payment_id, user_id)
        )
    
def get_payment(user_id, payment_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "SELECT * FROM payments WHERE id = ? AND user_id = ?",
            (payment_id, user_id)
        )
        return cursor.fetchone()

def list_payments(user_id):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        cursor = connection.execute(
            "SELECT * FROM payments WHERE user_id = ?",
            (user_id,)
        )
        return cursor.fetchall()

def create_account_related_document(user_id, order_or_sale_id, belonging, filename, content_type, content,analysis):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection, connection:
        connection.execute(
            """
            INSERT INTO account_related_documents (
                user_id,
                order_or_sale_id,
                belonging,
                filename,
                content_type,
                content,
                analysis_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, order_or_sale_id, belonging, filename, content_type, content,analysis)
        )
        
    
