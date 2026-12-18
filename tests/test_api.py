import io
import json
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookiejar import CookieJar
from email.message import EmailMessage
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import uvicorn
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from unittest.mock import patch

import docs_analysis.ai_analysis as ai_analysis
import api_server
import db_manager
from fastapi_app.app import app
from business_managers import goods_transfer
from business_managers.contract_maker import sale_invoice
from business_managers import receipt_manager
import docs_analysis.excel_analysis as excel_analysis
import docs_analysis.image_analysis as image_analysis
from business_managers import order_manager
from business_managers import sale_manager
from business_managers import mail_manager
from business_managers import mail_attachments, outcall_api
import business_managers.contract_maker.import_packinglist as import_packinglist
from mail_server import mail_server
import docs_analysis.pdf_analysis as pdf_analysis
import pandas as pd
from openpyxl import Workbook, load_workbook
from ollama import ResponseError
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from tests.test_coo_integration import certificate_result


class ApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_database_path = db_manager.DATABASE_PATH
        db_manager.DATABASE_PATH = Path(self.temp_dir.name) / "test.db"
        db_manager.initialize_database()
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen()
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True
        )
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and self.thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not self.server.started:
            raise RuntimeError("FastAPI test server did not start")
        self.base_url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def test_local_environment_file_loads_without_overriding_process_values(self):
        env_path = Path(self.temp_dir.name) / ".env"
        env_path.write_text(
            "AI_API_KEY=local-key\nAI_MODEL='local-model'\n",
            encoding="utf-8",
        )
        with patch.object(api_server, "LOCAL_ENV_PATH", env_path), patch.dict(
            api_server.os.environ,
            {"AI_API_KEY": "process-key"},
        ):
            api_server.os.environ.pop("AI_MODEL", None)
            api_server.load_local_environment()

            self.assertEqual(api_server.os.environ["AI_API_KEY"], "process-key")
            self.assertEqual(api_server.os.environ["AI_MODEL"], "local-model")

    def test_database_initialization_migrates_existing_upload_table(self):
        legacy_database = Path(self.temp_dir.name) / "legacy.db"
        with closing(sqlite3.connect(legacy_database)) as connection, connection:
            connection.execute(
                """CREATE TABLE uploads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    content BLOB NOT NULL
                )"""
            )

        with patch.object(db_manager, "DATABASE_PATH", legacy_database):
            db_manager.initialize_database()

        with closing(sqlite3.connect(legacy_database)) as connection, connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(uploads)")
            }
        self.assertTrue(
            {"ai_analysis", "ai_model", "ai_analyzed_at"}.issubset(columns)
        )

    def test_order_payment_exchange_rates_migrate_for_existing_records(self):
        with closing(sqlite3.connect(":memory:")) as connection, connection:
            connection.execute(
                "CREATE TABLE orders (id INTEGER PRIMARY KEY, pricing_inputs TEXT)"
            )
            connection.execute(
                "INSERT INTO orders VALUES (1, '{\"fx_cny_per_usd\": \"6.7\"}')"
            )
            connection.execute(
                """CREATE TABLE payments (
                    id INTEGER PRIMARY KEY, order_id INTEGER, currency TEXT
                )"""
            )
            connection.executemany(
                "INSERT INTO payments (id, order_id, currency) VALUES (?, 1, ?)",
                [(1, "CNY"), (2, "USD"), (3, "EUR")],
            )
            db_manager.initialize_payments(connection)
            rates = dict(connection.execute(
                "SELECT currency, exchange_rate FROM payments ORDER BY id"
            ))
        self.assertEqual(rates, {"CNY": 6.7, "USD": 1.0, "EUR": None})

    def test_company_chinese_fields_migrate_legacy_profiles(self):
        legacy_database = Path(self.temp_dir.name) / "legacy_profiles.db"
        with closing(sqlite3.connect(legacy_database)) as connection, connection:
            connection.execute(
                """CREATE TABLE users (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL,
                    password_salt BLOB NOT NULL, password_hash BLOB NOT NULL,
                    company_name TEXT, company_address TEXT,
                    foreign_bank_account TEXT, cny_bank_account TEXT
                )"""
            )
            connection.execute(
                "INSERT INTO users VALUES (1, 'user', X'01', X'02', 'Seller', 'Address', '', '')"
            )
            connection.execute(
                """CREATE TABLE company_profiles (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                    company_name TEXT NOT NULL, company_address TEXT NOT NULL,
                    foreign_bank_account TEXT, cny_bank_account TEXT
                )"""
            )
            connection.execute(
                "INSERT INTO company_profiles VALUES (1, 1, 'Extra', 'Extra address', '', '')"
            )
        with patch.object(db_manager, "DATABASE_PATH", legacy_database):
            db_manager.initialize_database()
            db_manager.initialize_database()
            with closing(sqlite3.connect(legacy_database)) as connection:
                for table, name in (("users", "Seller"), ("company_profiles", "Extra")):
                    self.assertEqual(
                        connection.execute(
                            f"SELECT company_name, company_name_zh, company_address_zh FROM {table}"
                        ).fetchone(),
                        (name, None, None),
                    )
                self.assertIsNone(connection.execute("SELECT mail_address FROM users").fetchone()[0])

    def test_quotation_date_column_is_created_and_migrated(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            columns = {
                row[1]: row[2]
                for row in connection.execute("PRAGMA table_info(cotton_quotation_summary)")
            }
        self.assertEqual(columns["quotation_date"], "TEXT")

        legacy_database = Path(self.temp_dir.name) / "legacy_quotations.db"
        with closing(sqlite3.connect(legacy_database)) as connection, connection:
            connection.execute(
                "CREATE TABLE cotton_quotation_summary "
                "(row_number INTEGER PRIMARY KEY, batch_number TEXT)"
            )
            connection.execute(
                "INSERT INTO cotton_quotation_summary VALUES (1, 'existing')"
            )

        with patch.object(db_manager, "DATABASE_PATH", legacy_database):
            db_manager.initialize_database()
            with closing(sqlite3.connect(legacy_database)) as connection, connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT batch_number, quotation_date FROM cotton_quotation_summary"
                    ).fetchone(),
                    ("existing", None),
                )

                connection.execute(
                    "UPDATE cotton_quotation_summary SET quotation_date = ?",
                    ("2026-11-23",),
                )
            db_manager.initialize_database()

        with closing(sqlite3.connect(legacy_database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT batch_number, quotation_date FROM cotton_quotation_summary"
                ).fetchone(),
                ("existing", "2026-11-23"),
            )

    def test_delivery_date_migration_preserves_existing_orders(self):
        legacy_database = Path(self.temp_dir.name) / "legacy_orders.db"
        with closing(sqlite3.connect(legacy_database)) as connection, connection:
            connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, created_at TEXT)")
            connection.execute("INSERT INTO orders VALUES (1, '2026-01-01')")
        with patch.object(db_manager, "DATABASE_PATH", legacy_database):
            db_manager.initialize_database()
            db_manager.initialize_database()
        with closing(sqlite3.connect(legacy_database)) as connection:
            self.assertEqual(
                connection.execute("SELECT id, created_at, delivery_date, package_unit FROM orders").fetchone(),
                (1, "2026-01-01", None, "BAGS"),
            )

    def test_cotton_quotation_workbook_is_imported_once_for_authenticated_users(self):
        workbook_path = Path(self.temp_dir.name) / "cotton_quotation.xlsx"
        workbook = Workbook()
        row_values = {
            "image_label": "图1",
            "batch_number": "000123",
            "processor": "测试棉业",
            "origin": "新疆",
            "gross_price_cny_per_ton": 17700,
            "basis_cny_per_ton": 840,
            "strength_average": 31.2,
        }
        for index, sheet_config in enumerate(excel_analysis.COTTON_QUOTATION_SHEETS):
            worksheet = workbook.active if index == 0 else workbook.create_sheet()
            worksheet.title = sheet_config["worksheet"]
            worksheet.append(
                [header for _column, header, _column_type in sheet_config["columns"]]
            )
            worksheet.append(
                [
                    row_values.get(column)
                    for column, _header, _column_type in sheet_config["columns"]
                ]
            )
        workbook.save(workbook_path)
        workbook.close()

        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            for sheet_config in excel_analysis.QUOTATION_SHEETS:
                connection.execute(f"DELETE FROM {sheet_config['table']}")
            connection.execute("CREATE TABLE cotton_quotation_prices (id INTEGER)")
            connection.execute("CREATE TABLE cotton_quotation_strength (id INTEGER)")

        with patch.object(db_manager, "COTTON_QUOTATION_PATH", workbook_path):
            db_manager.initialize_database()

        with patch.object(db_manager, "COTTON_QUOTATION_PATH", workbook_path):
            db_manager.initialize_database()

        unauthorized = self.request("/api/cotton-quotations")
        self.assertEqual(unauthorized.code, 401)
        self.assertEqual(self.register().code, 201)
        response = self.request("/api/cotton-quotations")
        self.assertEqual(response.code, 200)
        sheets = json.loads(response.read())["sheets"]
        self.assertEqual(
            set(sheets),
            {"quotation_summary", "sesame", "peanut", "peanut_meal"},
        )
        self.assertEqual(len(sheets["quotation_summary"]), 1)
        self.assertEqual(sheets["sesame"], [])
        self.assertEqual(sheets["peanut"], [])
        self.assertEqual(sheets["peanut_meal"], [])
        self.assertEqual(sheets["quotation_summary"][0]["batch_number"], "000123")
        self.assertIsNone(sheets["quotation_summary"][0]["quotation_date"])
        self.assertEqual(sheets["quotation_summary"][0]["gross_price_cny_per_ton"], 17700)
        self.assertEqual(
            sheets["quotation_summary"][0]["source_filename"],
            workbook_path.name,
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name LIKE 'cotton_quotation_%'"
                )
            }
        self.assertEqual(tables, {"cotton_quotation_summary"})

    def test_existing_quotation_dates_are_backfilled_only_when_missing(self):
        upload_id, _ = db_manager.create_upload(
            None, "quote.xlsx", "application/octet-stream", b"test"
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE uploads SET uploaded_at = ? WHERE id = ?",
                ("2025-01-02 23:59:59", upload_id),
            )
            connection.execute("DELETE FROM cotton_quotation_summary")
            connection.executemany(
                "INSERT INTO cotton_quotation_summary "
                "(row_number, source_upload_id, quotation_date) VALUES (?, ?, ?)",
                [(1, upload_id, None), (2, upload_id, "2024-12-31"), (3, None, None)],
            )

        db_manager.initialize_database()
        db_manager.initialize_database()
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            dates = connection.execute(
                "SELECT quotation_date FROM cotton_quotation_summary ORDER BY row_number"
            ).fetchall()
        self.assertEqual(dates, [("2025-01-02",), ("2024-12-31",), (None,)])

    def test_analyzing_cotton_excel_imports_rows_idempotently(self):
        self.assertEqual(self.request("/api/cotton-quotations").code, 401)
        self.assertEqual(self.register().code, 201)
        workbook = io.BytesIO()
        pd.DataFrame(
            {
                "批号": ["000200", "000201"],
                "加工单位": ["测试棉业甲", "测试棉业乙"],
                "产地": ["新疆", "新疆"],
                "毛重单价(元/吨)": [17700, None],
                "基差(元/吨)": [None, 840],
                "马克隆值": [4.5, 4.7],
            }
        ).to_excel(workbook, index=False, sheet_name="本次报价", startrow=1)
        upload_response = self.upload(
            "cotton_upload.xlsx",
            workbook.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE uploads SET uploaded_at = ? WHERE id = ?",
                ("2025-01-02 23:59:59", upload_id),
            )

        response = self.request(f"/api/uploads/{upload_id}?analyze=1")
        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        self.assertEqual(result["analysis"]["type"], "excel")
        self.assertEqual(
            result["cotton_quotation_import"],
            {
                "rows_found": 2,
                "rows_inserted": 2,
                "already_imported": False,
            },
        )

        repeated = self.request(f"/api/uploads/{upload_id}?analyze=1")
        self.assertEqual(repeated.code, 200)
        self.assertEqual(
            json.loads(repeated.read())["cotton_quotation_import"],
            {
                "rows_found": 2,
                "rows_inserted": 0,
                "already_imported": True,
            },
        )
        quotations = json.loads(self.request("/api/cotton-quotations").read())
        imported_rows = quotations["sheets"]["quotation_summary"]
        self.assertEqual(
            [row["batch_number"] for row in imported_rows if row["source_filename"] == "cotton_upload.xlsx"],
            ["000201", "000200"],
        )
        self.assertEqual(
            [row["quotation_date"] for row in imported_rows if row["source_filename"] == "cotton_upload.xlsx"],
            ["2025-01-02", "2025-01-02"],
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            dates = connection.execute(
                "SELECT quotation_date FROM cotton_quotation_summary "
                "WHERE source_upload_id = ? ORDER BY row_number",
                (upload_id,),
            ).fetchall()
        self.assertEqual(dates, [("2025-01-02",), ("2025-01-02",)])

        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        second_user = {
            "mode": "register",
            "username": "api_test_user_two",
            "password": "SecretPass123",
            "confirm_password": "SecretPass123",
        }
        self.assertEqual(
            self.request(
                "/api/auth",
                "POST",
                json.dumps(second_user).encode(),
                {"Content-Type": "application/json"},
            ).code,
            201,
        )
        second_user_data = json.loads(
            self.request("/api/cotton-quotations").read()
        )["sheets"]["quotation_summary"]
        self.assertEqual(
            [row["batch_number"] for row in second_user_data if row["source_filename"] == "cotton_upload.xlsx"],
            ["000201", "000200"],
        )

    def test_quotation_management_orders_and_restricts_updates(self):
        headers = {"Content-Type": "application/json"}
        update = json.dumps({
            "quotation_date": "2026-03-04",
            "gross_price_cny_per_ton": "18300.5",
            "batch_number": "000007",
        }).encode()
        self.assertEqual(self.request(
            "/api/cotton-quotations/1", "PATCH", update, headers
        ).code, 401)
        self.assertEqual(self.register().code, 201)
        upload_response = self.upload("quote.xlsx", b"test", "application/octet-stream")
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("DELETE FROM cotton_quotation_summary")
            connection.executemany(
                "INSERT INTO cotton_quotation_summary "
                "(row_number, batch_number, quotation_date, source_upload_id) "
                "VALUES (?, ?, ?, ?)",
                [
                    (1, "old", "2024-01-01", upload_id),
                    (2, "same-first", "2025-01-02", upload_id),
                    (3, "same-second", "2025-01-02", upload_id),
                    (4, "newest", "2026-01-01", upload_id),
                    (5, "middle", "2025-12-01", upload_id),
                    (6, "undated", None, None),
                ],
            )
        records = json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"]
        self.assertEqual([row["row_number"] for row in records], [4, 5, 3, 2, 1, 6])
        self.assertTrue(records[0]["editable"])
        self.assertFalse(records[-1]["editable"])

        for invalid in (
            {"quotation_date": "2025-02-29"},
            {"quotation_date": ""},
            {"package_count": "1.5"},
            {"package_count": "9223372036854775808"},
            {"gross_price_cny_per_ton": "NaN"},
            {"source_upload_id": "1"},
            {},
        ):
            response = self.request(
                "/api/cotton-quotations/5", "PATCH",
                json.dumps(invalid).encode(), headers,
            )
            self.assertEqual(response.code, 400, invalid)
        self.assertEqual(self.request(
            "/api/cotton-quotations/6", "PATCH", update, headers
        ).code, 404)
        self.assertEqual(self.request(
            "/api/cotton-quotations/999", "PATCH", update, headers
        ).code, 404)
        self.assertEqual(self.request(
            "/api/cotton-quotations/5", "PATCH", update, headers
        ).code, 200)
        updated = json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"][0]
        self.assertEqual(updated["row_number"], 5)
        self.assertEqual(updated["batch_number"], "000007")
        self.assertEqual(updated["gross_price_cny_per_ton"], 18300.5)
        self.assertEqual(updated["quotation_date"], "2026-03-04")
        self.assertEqual(updated["source_filename"], None)

        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        other = {"mode": "register", "username": "other_user", "password": "SecretPass123",
                 "confirm_password": "SecretPass123"}
        self.assertEqual(self.request("/api/auth", "POST", json.dumps(other).encode(), headers).code, 201)
        self.assertEqual(self.request(
            "/api/cotton-quotations/5", "PATCH", update, headers
        ).code, 404)
        records = json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"]
        self.assertFalse(any(row["editable"] for row in records))
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT batch_number, quotation_date, gross_price_cny_per_ton "
                "FROM cotton_quotation_summary WHERE row_number = 5"
            ).fetchone(), ("000007", "2026-03-04", 18300.5))
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        owner = {"mode": "login", "username": "api_test_user", "password": "SecretPass123"}
        self.assertEqual(self.request("/api/auth", "POST", json.dumps(owner).encode(), headers).code, 200)
        self.assertEqual(self.request(f"/api/uploads/{upload_id}", "DELETE").code, 200)
        self.assertEqual(self.request(
            "/api/cotton-quotations/5", "PATCH", update, headers
        ).code, 404)
        preflight = self.request("/api/cotton-quotations/5", "OPTIONS")
        self.assertIn("PATCH", preflight.headers["Access-Control-Allow-Methods"])

    def test_create_order_saves_quote_and_recalculated_pricing(self):
        headers = {"Content-Type": "application/json"}
        pricing = {
            "direct_buyer_bid_cny_per_ton": "", "buyer_bid_vat_inclusive": "true",
            "domestic_benchmark_cny_per_ton": "15360", "benchmark_vat_inclusive": "true",
            "quality_discount_cny_per_ton": "500", "quality_discount_basis": "gross",
            "domestic_sales_vat_percent": "9", "fx_cny_per_usd": "6.7",
            "duty_percent": "0", "import_vat_percent": "9",
            "import_vat_recoverable_percent": "100", "quota_cost_cny_per_ton": "4200",
            "quota_recoverable_vat_cny_per_ton": "0", "other_nonrecoverable_cost_cny_per_ton": "500",
            "other_recoverable_vat_cny_per_ton": "0", "target_profit_cny_per_ton": "300",
            "supplier_quote_usd_per_ton": "1150", "supplier_quote_basis": "FOB",
            "ocean_freight_usd_per_ton": "40", "insurance_usd_per_ton": "5",
            "other_cif_cost_usd_per_ton": "5", "quantity_tons": "100",
        }
        fields = {f"pricing_{key}": value for key, value in pricing.items()}
        fields.update({
            "benchmark_source": "manual",
            "delivery_date": "2026-12-10",
            "quotation_batch_number": "000123",
            "quotation_product": "棉花",
            "quotation_origin": "苏丹",
            "quotation_quotation_date": "2026-11-23",
            "quotation_source_filename": "quote.xlsx",
        })
        body = lambda data: json.dumps(data).encode()
        self.assertEqual(self.request("/api/orders").code, 401)
        self.assertEqual(self.request("/api/orders/1").code, 401)
        self.assertEqual(self.request("/api/orders/1/documents").code, 401)
        self.assertEqual(
            self.request(
                "/api/orders/1/documents/purchase_contract", "POST"
            ).code,
            401,
        )
        self.assertEqual(self.request("/api/orders/1", "DELETE").code, 401)
        self.assertEqual(self.request("/api/orders/1", "PATCH", body({}), headers).code, 401)
        self.assertEqual(self.request("/api/orders", "POST", body(fields), headers).code, 401)
        self.assertEqual(self.register().code, 201)
        supplier = self.request(
            "/api/suppliers",
            "POST",
            body({
                "short_name": "Test Supplier",
                "company_name": "Test Cotton Export Company",
                "company_address": "Khartoum, Sudan",
                "bank_account": "IBAN TEST-123",
            }),
            headers,
        )
        self.assertEqual(supplier.code, 201)
        supplier_id = json.loads(supplier.read())["supplier"]["id"]
        updated_supplier = {
            "short_name": "Test Supplier",
            "company_name": "Test Cotton Export Company",
            "company_address": "Khartoum, Sudan",
            "bank_account": "IBAN UPDATED-123",
        }
        supplier_update = self.request(
            f"/api/suppliers/{supplier_id}",
            "PATCH",
            body(updated_supplier),
            headers,
        )
        self.assertEqual(supplier_update.code, 200)
        self.assertEqual(
            json.loads(supplier_update.read())["supplier"]["bank_account"],
            updated_supplier["bank_account"],
        )
        fields["supplier_id"] = str(supplier_id)
        profile_values = {
            "company_name": "Buyer Company Ltd.",
            "company_address": "Shanghai, China",
            "foreign_bank_account": "",
            "cny_bank_account": "",
        }
        self.assertEqual(
            self.request(
                "/api/user-profile",
                "PATCH",
                body(profile_values),
                headers,
            ).code,
            200,
        )
        self.assertEqual(json.loads(self.request("/api/orders").read()), {"orders": []})
        quotations = json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"]
        fields["quotation_id"] = str(quotations[0]["row_number"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE cotton_quotation_summary SET batch_number=?, product=?, origin=?, quotation_date=?, "
                "source_filename=?, net_weight_tons=? WHERE row_number=?",
                ("original", "棉花", "苏丹", "2026-11-23", "quote.xlsx", 100, int(fields["quotation_id"])),
            )
        for invalid in (
            {**fields, "pricing_quantity_tons": ""},
            {**fields, "pricing_quantity_tons": "-1"},
            {**fields, "pricing_supplier_quote_usd_per_ton": "0"},
            {**fields, "pricing_quantity_tons": "99"},
            {**fields, "quotation_quotation_date": "2026-02-30"},
            {**fields, "quotation_quotation_date": ""},
            {**fields, "delivery_date": ""},
            {**fields, "delivery_date": "2026-02-30"},
            {**fields, "package_unit": ""},
            {**fields, "package_unit": "BOXES"},
            {**fields, "quotation_id": "999999"},
            {**fields, "unexpected": "value"},
        ):
            self.assertEqual(self.request("/api/orders", "POST", body(invalid), headers).code, 400)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
        response = self.request("/api/orders", "POST", body(fields), headers)
        self.assertEqual(response.code, 201)
        order_id = json.loads(response.read())["order"]["id"]
        db_manager.initialize_database()
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            row = connection.execute(
                "SELECT user_id, source_quotation_id, batch_number, product, origin, quotation_date, "
                "source_filename, quantity_tons, supplier_price_usd_per_ton, "
                "supplier_quote_basis, pricing_inputs, pricing_result "
                "FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            original_batch = connection.execute(
                "SELECT batch_number FROM cotton_quotation_summary WHERE row_number = ?",
                (int(fields["quotation_id"]),),
            ).fetchone()[0]
        self.assertEqual(row[1:10], (int(fields["quotation_id"]), "original", "棉花", "苏丹",
                                    "2026-11-23", "quote.xlsx", 100, 1150, "FOB"))
        self.assertEqual(json.loads(row[10]), pricing)
        self.assertEqual(json.loads(row[11])["supplier_evaluation"]["cif_usd_per_ton"], 1200)
        self.assertIsNotNone(row[0])
        self.assertEqual(original_batch, "original")
        self.assertEqual(self.request("/api/orders", "POST", body(fields), headers).code, 409)
        quotations = json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"]
        self.assertTrue(next(q for q in quotations if q["row_number"] == int(fields["quotation_id"]))["ordered"])
        manual = {**fields, "quotation_id": "", "package_unit": "CARTONS"}
        manual_response = self.request("/api/orders", "POST", body(manual), headers)
        self.assertEqual(manual_response.code, 201)
        manual_id = json.loads(manual_response.read())["order"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            manual_row = connection.execute(
                "SELECT source_quotation_id, quotation_date FROM orders ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(manual_row[0])
        self.assertEqual(manual_row[1], "2026-11-23")
        manual_quote = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == manual_row[0])
        self.assertTrue(manual_quote["ordered"])
        self.assertTrue(manual_quote["editable"])
        self.assertEqual(manual_quote["net_weight_tons"], 100)
        self.assertEqual(manual_quote["batch_number"], "000123")
        orders = json.loads(self.request("/api/orders").read())["orders"]
        self.assertEqual([order["id"] for order in orders], [manual_id, order_id])
        self.assertEqual(orders[1]["batch_number"], "original")
        self.assertEqual(orders[1]["product"], "棉花")
        self.assertEqual(orders[1]["origin"], "苏丹")
        self.assertEqual(orders[1]["source_filename"], "quote.xlsx")
        self.assertEqual(orders[1]["supplier_id"], supplier_id)
        self.assertEqual(
            orders[1]["supplier_company_name"], "Test Cotton Export Company"
        )
        self.assertEqual(orders[1]["pricing_inputs"], pricing)
        self.assertEqual(orders[1]["delivery_date"], "2026-12-10")
        self.assertEqual(orders[1]["package_unit"], "BAGS")
        self.assertEqual(orders[0]["package_unit"], "CARTONS")
        self.assertEqual(orders[1]["pricing_result"]["supplier_evaluation"]["cif_usd_per_ton"], 1200)
        self.assertNotIn("user_id", orders[1])
        documents_path = f"/api/orders/{order_id}/documents"
        self.assertEqual(
            json.loads(self.request(documents_path).read()),
            {
                "documents": [],
                "related_documents": [],
                "sales": [],
                "waybills": [],
                "goods_transfers": [],
                "sale_invoices": [],
                "has_intermediary": False,
            },
        )
        generated = self.request(
            f"{documents_path}/purchase_contract", "POST"
        )
        self.assertEqual(generated.code, 201)
        generated_document = json.loads(generated.read())["document"]
        self.assertEqual(generated_document["document_type"], "purchase_contract")
        self.assertEqual(
            generated_document["filename"],
            f"purchase-contract-{order_id}.pdf",
        )
        self.assertEqual(
            self.request(
                f"{documents_path}/purchase_contract", "POST"
            ).code,
            200,
        )
        documents = json.loads(self.request(documents_path).read())["documents"]
        self.assertEqual(len(documents), 1)
        boundary = "order-document-boundary"
        related_body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="invoice.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode() + b"%PDF related document" + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="origin.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode() + b"PNG related document" + f"\r\n--{boundary}--\r\n".encode()
        related_analysis = {
            "category": "bill_of_lading",
            "category_label": "bill_of_lading",
            "fields": {
                "document_number": "BL-2026-001",
                "BL_NUMBER": "BL-2026-001",
                "BL_NET_WEIGHT": "100000",
                "GROSS_WEIGHT": "120000",
                "WEIGHT_UNIT": "KGS",
                "DEPARTURE_DATE": "2026-11-01",
                "ARRIVAL_DATE": "2026-12-01",
                "PACK_NUMBER": "500",
                "PACK_UNIT": "BALES",
                "VOYAGE_NUMBER": "V001",
                "COO_INOVICE_NUMBER": "INV-88",
                "COO_INVOICE_DATE": "2026-10-28",
            },
            "text": "BILL OF LADING\nB/L No: BL-2026-001",
            "waybill": {
                "BL_NUMBER": "BL-2026-001",
                "BL_NET_WEIGHT": "100000",
                "GROSS_WEIGHT": "120000",
                "WEIGHT_UNIT": "KGS",
                "DEPARTURE_DATE": "2026-11-01",
                "ARRIVAL_DATE": "2026-12-01",
                "PACK_NUMBER": "500",
                "PACK_UNIT": "BALES",
                "VOYAGE_NUMBER": "V001",
                "COO_INOVICE_NUMBER": "INV-88",
                "COO_INVOICE_DATE": "2026-10-28",
            },
            "matched": True,
            "source": "pdf",
            "page_count": 1,
        }
        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.target = target
                self.args = args
            def start(self):
                self.target(*self.args)

        with patch.object(
            api_server,
            "analyze_pdf_shipping_document",
            return_value=related_analysis,
        ), patch.object(
            api_server,
            "analyze_image_shipping_document",
            return_value=related_analysis,
        ), patch.object(api_server.threading, "Thread", ImmediateThread):
            related = self.request(
                f"{documents_path}/related_documents",
                "POST",
                related_body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(related.code, 201)
        uploaded_documents = json.loads(related.read())["documents"]
        self.assertEqual(len(uploaded_documents), 2)
        related_document = next(
            item for item in uploaded_documents
            if item["filename"] == "invoice.pdf"
        )
        self.assertEqual(related_document["filename"], "invoice.pdf")
        related_document = next(
            item
            for item in json.loads(
                self.request(documents_path).read()
            )["related_documents"]
            if item["filename"] == "invoice.pdf"
        )
        self.assertEqual(related_document["category"], "bill_of_lading")
        self.assertEqual(
            related_document["analysis"]["fields"]["document_number"],
            "BL-2026-001",
        )
        waybill = next(
            item
            for item in json.loads(
                self.request(documents_path).read()
            )["waybills"]
            if item["related_document_id"] == related_document["id"]
        )
        self.assertEqual(waybill["BL_NET_WEIGHT"], "100000")
        self.assertEqual(waybill["GROSS_WEIGHT"], "120000")
        all_waybills = json.loads(self.request("/api/waybills").read())["waybills"]
        self.assertEqual(len(all_waybills), 1)
        self.assertEqual(
            set(all_waybills[0]["related_document_ids"]),
            {document["id"] for document in uploaded_documents},
        )
        self.assertTrue(all(
            item["order_id"] == order_id for item in all_waybills
        ))
        self.assertTrue(any(
            item["BL_NUMBER"] == "BL-2026-001" for item in all_waybills
        ))
        self.assertTrue(all(
            item["product"] == "棉花" and item["origin"] == "苏丹"
            for item in all_waybills
        ))
        changed_waybill = {**related_analysis["waybill"], "VOYAGE_NUMBER": "V002"}
        self.assertEqual(
            self.request(
                f"/api/orders/{order_id}/related-documents/"
                f"{related_document['id']}/waybill",
                "PATCH",
                json.dumps(changed_waybill).encode(),
                headers,
            ).code,
            200,
        )
        self.assertEqual(
            self.request(
                f"/api/orders/{order_id}/related-documents/{related_document['id']}",
                "PATCH",
                json.dumps({
                    "summary": "提单核验完成",
                }).encode(),
                headers,
            ).code,
            200,
        )
        reviewed = next(
            item
            for item in json.loads(
                self.request(f"/api/orders/{order_id}/documents").read()
            )["related_documents"]
            if item["id"] == related_document["id"]
        )
        self.assertEqual(reviewed["summary"], "提单核验完成")
        self.assertNotEqual(reviewed["recognized_text"], "edited OCR content")
        origin_document = next(
            item for item in uploaded_documents
            if item["filename"] == "origin.png"
        )
        self.assertEqual(
            self.request(
                f"/api/orders/{order_id}/related-documents/"
                f"{origin_document['id']}",
                "DELETE",
            ).code,
            200,
        )
        downloaded_related = self.request(
            f"/api/orders/{order_id}/related-documents/"
            f"{related_document['id']}/content"
        )
        self.assertEqual(downloaded_related.read(), b"%PDF related document")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM order_documents "
                    "WHERE order_id = ?",
                    (order_id,),
                ).fetchone()[:1],
                (1,),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM order_related_documents "
                    "WHERE order_id = ?",
                    (order_id,),
                ).fetchone()[0],
                1,
            )
        contract = self.request(
            f"{documents_path}/purchase_contract/content"
        )
        self.assertEqual(contract.code, 200)
        self.assertEqual(contract.headers.get_content_type(), "application/pdf")
        self.assertIn(
            f"purchase-contract-{order_id}.pdf",
            contract.headers["Content-Disposition"],
        )
        contract_pdf = contract.read()
        self.assertTrue(contract_pdf.startswith(b"%PDF"))
        contract_text = "".join(
            page.extract_text() or ""
            for page in PdfReader(io.BytesIO(contract_pdf)).pages
        )
        self.assertIn("SALES CONTRACT", contract_text)
        self.assertRegex(contract_text, r"PC-COT-TES-\d{8}")
        self.assertIn("Test Cotton Export Company", contract_text)
        self.assertIn("Khartoum, Sudan", contract_text)
        self.assertIn("Buyer Company Ltd.", contract_text)
        self.assertIn("Shanghai, China", contract_text)
        self.assertLess(
            contract_text.count("The buyer hereby confirmed"),
            2,
        )
        self.assertIn("115,000.00", contract_text)
        self.assertNotIn("{quantity}", contract_text)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        other_user = {
            "mode": "register", "username": "other_user",
            "password": "SecretPass123", "confirm_password": "SecretPass123",
        }
        self.assertEqual(self.request("/api/auth", "POST", body(other_user), headers).code, 201)
        other_supplier = self.request(
            "/api/suppliers",
            "POST",
            body({
                "short_name": "Other",
                "company_name": "Other Supplier Co.",
                "company_address": "Other address",
                "bank_account": "",
            }),
            headers,
        )
        other_supplier_id = str(json.loads(other_supplier.read())["supplier"]["id"])
        other_fields = {**fields, "supplier_id": other_supplier_id}
        other_manual = {**manual, "supplier_id": other_supplier_id}
        self.assertEqual(json.loads(self.request("/api/orders").read()), {"orders": []})
        self.assertEqual(json.loads(self.request("/api/waybills").read()), {"waybills": []})
        self.assertEqual(self.request(documents_path).code, 404)
        self.assertEqual(
            self.request(
                f"{documents_path}/purchase_contract/content"
            ).code,
            404,
        )
        stored_order = orders[1]
        update_fields = {key: value for key, value in fields.items() if key != "quotation_id"}
        for name in (*order_manager.quotation_manager.QUOTATION_TYPES, *order_manager.SOURCE_FIELDS):
            value = stored_order[name]
            update_fields[f"quotation_{name}"] = "" if value is None else str(value)
        self.assertEqual(self.request(f"/api/orders/{order_id}").code, 404)
        self.assertEqual(self.request(f"/api/orders/{order_id}", "PATCH", body(update_fields), headers).code, 404)
        self.assertEqual(self.request(f"/api/orders/{order_id}", "DELETE").code, 404)
        other_manual_quote = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == manual_row[0])
        self.assertFalse(other_manual_quote["editable"])
        self.assertEqual(self.request(f"/api/cotton-quotations/{manual_row[0]}", "PATCH", body({"batch_number": "other"}), headers).code, 404)
        self.assertEqual(
            self.request("/api/orders", "POST", body(other_fields), headers).code,
            409,
        )
        self.assertEqual(
            self.request("/api/orders", "POST", body(other_manual), headers).code,
            201,
        )
        self.assertEqual(len(json.loads(self.request("/api/orders").read())["orders"]), 1)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request("/api/auth", "POST", body({
            "mode": "login", "username": "api_test_user", "password": "SecretPass123",
        }), headers).code, 200)
        self.assertEqual(
            [order["id"] for order in json.loads(self.request("/api/orders").read())["orders"]],
            [manual_id, order_id],
        )
        self.assertEqual(json.loads(self.request(f"/api/orders/{order_id}").read())["order"]["id"], order_id)
        for unit in ("BALES", "BAGS", "PACKAGES", "PALLETS", "CASES", "CARTONS"):
            self.assertEqual(
                self.request(f"/api/orders/{order_id}", "PATCH",
                             body({**update_fields, "package_unit": unit}), headers).code,
                200,
            )
            self.assertEqual(
                json.loads(self.request(f"/api/orders/{order_id}").read())["order"]["package_unit"],
                unit,
            )
        self.assertEqual(
            self.request(f"/api/orders/{order_id}", "PATCH",
                         body({**update_fields, "package_unit": "BOXES"}), headers).code,
            400,
        )
        unchanged_fields = dict(update_fields)
        unchanged_fields.pop("supplier_id", None)
        unchanged_fields.pop("intermediary_id", None)
        self.assertEqual(
            self.request(
                f"/api/orders/{order_id}",
                "PATCH",
                body(unchanged_fields),
                headers,
            ).code,
            200,
        )
        self.assertEqual(
            json.loads(self.request(f"/api/orders/{order_id}").read())["order"]["package_unit"],
            "CARTONS",
        )
        intermediary = self.request(
            "/api/suppliers",
            "POST",
            body({
                "short_name": "Broker",
                "company_name": "Cotton Intermediary Ltd.",
                "company_address": "Khartoum, Sudan",
                "bank_account": "Broker account",
            }),
            headers,
        )
        intermediary_id = str(json.loads(intermediary.read())["supplier"]["id"])
        edited = {
            **update_fields, "quotation_batch_number": "snapshot-edited",
            "quotation_quotation_date": "2026-11-25", "delivery_date": "2026-12-20",
            "intermediary_id": intermediary_id,
            "pricing_supplier_quote_usd_per_ton": "1200",
            "pricing_quantity_tons": "125",
        }
        self.assertEqual(self.request(f"/api/orders/{order_id}", "PATCH", body({**edited, "delivery_date": ""}), headers).code, 400)
        self.assertEqual(self.request(f"/api/orders/{order_id}", "PATCH", body(edited), headers).code, 200)
        edited_order = json.loads(self.request(f"/api/orders/{order_id}").read())["order"]
        self.assertEqual((edited_order["batch_number"], edited_order["delivery_date"], edited_order["quantity_tons"]), ("snapshot-edited", "2026-12-20", 125))
        self.assertEqual(edited_order["pricing_result"]["supplier_evaluation"]["cif_usd_per_ton"], 1250)
        remaining_documents = json.loads(
            self.request(f"/api/orders/{order_id}/documents").read()
        )["documents"]
        self.assertEqual(
            [item["document_type"] for item in remaining_documents],
            [],
        )
        related_documents = json.loads(
            self.request(f"/api/orders/{order_id}/documents").read()
        )["related_documents"]
        self.assertEqual(len(related_documents), 1)
        linked_generation = self.request(
            f"{documents_path}/purchase_contract", "POST"
        )
        self.assertEqual(linked_generation.code, 201)
        linked_documents = json.loads(linked_generation.read())["documents"]
        self.assertEqual(
            {item["document_type"] for item in linked_documents},
            {
                "supplier_intermediary_contract",
                "intermediary_user_contract",
            },
        )
        linked_pdf = self.request(
            f"{documents_path}/supplier_intermediary_contract/content"
        ).read()
        linked_text = "".join(
            page.extract_text() or ""
            for page in PdfReader(io.BytesIO(linked_pdf)).pages
        )
        self.assertIn("Test Cotton Export Company", linked_text)
        self.assertIn("Cotton Intermediary Ltd.", linked_text)
        buyer_pdf = self.request(
            f"{documents_path}/intermediary_user_contract/content"
        ).read()
        buyer_text = "".join(
            page.extract_text() or ""
            for page in PdfReader(io.BytesIO(buyer_pdf)).pages
        )
        self.assertIn("Cotton Intermediary Ltd.", buyer_text)
        self.assertIn("Buyer Company Ltd.", buyer_text)
        original_quote = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == int(fields["quotation_id"]))
        self.assertEqual(original_quote["batch_number"], "original")
        self.assertEqual(original_quote["quotation_date"], "2026-11-23")
        self.assertEqual(self.request(
            f"/api/cotton-quotations/{manual_row[0]}", "PATCH",
            body({"batch_number": "owner-edited"}), headers,
        ).code, 200)
        db_manager.initialize_database()
        manual_quote = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == manual_row[0])
        self.assertEqual(manual_quote["batch_number"], "owner-edited")
        self.assertTrue(manual_quote["ordered"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            ids = []
            for net, standard in ((0, 90), (None, None)):
                ids.append(connection.execute(
                    "INSERT INTO cotton_quotation_summary (net_weight_tons, standard_weight_tons) VALUES (?, ?)",
                    (net, standard),
                ).lastrowid)
        fallback = {**fields, "quotation_id": str(ids[0])}
        self.assertEqual(self.request("/api/orders", "POST", body(fallback), headers).code, 400)
        self.assertEqual(self.request("/api/orders", "POST", body({
            **fallback, "pricing_quantity_tons": "90",
        }), headers).code, 201)
        no_weight = {**fields, "quotation_id": str(ids[1]), "pricing_quantity_tons": "77"}
        self.assertEqual(self.request("/api/orders", "POST", body(no_weight), headers).code, 201)
        new_order = json.loads(self.request("/api/orders").read())["orders"][0]
        self.assertEqual(new_order["quantity_tons"], 77)
        self.assertIsNone(new_order["net_weight_tons"])
        self.assertEqual(new_order["quotation_date"], "2026-11-23")
        quote_without_date = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == ids[1])
        self.assertIsNone(quote_without_date["quotation_date"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            before = connection.execute("SELECT COUNT(*) FROM cotton_quotation_summary").fetchone()[0]
            connection.execute(
                "CREATE TRIGGER reject_test_order BEFORE INSERT ON orders "
                "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
            )
        self.assertEqual(self.request("/api/orders", "POST", body(manual), headers).code, 500)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM cotton_quotation_summary").fetchone()[0], before)
            connection.execute("DROP TRIGGER reject_test_order")
            race_id = connection.execute(
                "INSERT INTO cotton_quotation_summary (batch_number) VALUES (?)", ("race",)
            ).lastrowid
        race_fields = {**fields, "quotation_id": str(race_id)}
        barrier = threading.Barrier(2)
        def place_order():
            barrier.wait(timeout=5)
            try:
                order_manager.create_order(1, race_fields)
            except db_manager.QuotationAlreadyOrdered:
                return "duplicate"
            return "created"
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: place_order(), range(2)))
        self.assertCountEqual(results, ["created", "duplicate"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM orders WHERE source_quotation_id = ?", (race_id,)
            ).fetchone()[0], 1)
        self.assertEqual(self.request(f"/api/orders/{order_id}", "DELETE").code, 200)
        self.assertEqual(self.request(f"/api/orders/{order_id}").code, 404)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM order_documents WHERE order_id = ?",
                    (order_id,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM order_related_documents "
                    "WHERE order_id = ?",
                    (order_id,),
                ).fetchone()[0],
                0,
            )
        released = next(q for q in json.loads(self.request("/api/cotton-quotations").read())["sheets"]["quotation_summary"] if q["row_number"] == int(fields["quotation_id"]))
        self.assertFalse(released["ordered"])
        self.assertEqual(self.request("/api/orders", "POST", body(fields), headers).code, 201)

    def test_analyzing_luidao_fuzhong_cotton_headers_imports_rows(self):
        self.assertEqual(self.register().code, 201)
        workbook = io.BytesIO()
        pd.DataFrame(
            {
                "基差": [840],
                "产地（中文）": ["新疆"],
                "轧花厂": ["测试轧花厂"],
                "批号": ["000300"],
                "公重": [12.3],
                "毛重": [12.8],
                "包数": [50],
                "长度": [29],
                "颜色级": ["白棉1级"],
                "马克隆": [4.5],
                "整齐度": [82],
            }
        ).to_excel(workbook, index=False, sheet_name="报价")
        upload_response = self.upload(
            "路易达孚国产棉报价 11-03 external.xlsx",
            workbook.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        upload_id = json.loads(upload_response.read())["upload"]["id"]

        response = self.request(f"/api/uploads/{upload_id}?analyze=1")
        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        self.assertEqual(
            result["cotton_quotation_import"],
            {
                "rows_found": 1,
                "rows_inserted": 1,
                "already_imported": False,
            },
        )
        quotations = json.loads(self.request("/api/cotton-quotations").read())
        imported = next(
            row
            for row in quotations["sheets"]["quotation_summary"]
            if row["source_filename"] == "路易达孚国产棉报价 11-03 external.xlsx"
        )
        self.assertEqual(imported["batch_number"], "000300")
        self.assertEqual(imported["processor"], "测试轧花厂")
        self.assertEqual(imported["origin"], "新疆")

    def tearDown(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        self.socket.close()
        if self.thread.is_alive():
            raise RuntimeError("FastAPI test server did not stop")
        db_manager.DATABASE_PATH = self.original_database_path
        self.temp_dir.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        request_headers = {"Origin": "http://127.0.0.1:5500"}
        if headers:
            request_headers.update(headers)
        request = Request(
            self.base_url + path,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            return self.opener.open(request)
        except HTTPError as error:
            return error

    def register(self):
        return self.request(
            "/api/auth",
            "POST",
            json.dumps(
                {
                    "mode": "register",
                    "username": "api_test_user",
                    "password": "SecretPass123",
                    "confirm_password": "SecretPass123",
                }
            ).encode(),
            {"Content-Type": "application/json"},
        )

    def test_sales_and_company_profiles_are_owned_and_persisted(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.request("/api/company-profiles").code, 401)
        self.assertEqual(self.request("/api/orders/1/sales").code, 401)
        self.assertEqual(self.register().code, 201)
        default = {
            "company_name": "Default Seller", "company_address": "Default address",
            "foreign_bank_account": "USD bank", "cny_bank_account": "CNY bank",
        }
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(default), headers).code, 200)
        extra = {**default, "company_name": "Second Seller"}
        response = self.request("/api/company-profiles", "POST", body(extra), headers)
        self.assertEqual(response.code, 201)
        seller_id = str(json.loads(response.read())["id"])
        extra["company_address"] = "Second address"
        self.assertEqual(
            self.request(f"/api/company-profiles/{seller_id}", "PATCH", body(extra), headers).code, 200
        )
        profiles = json.loads(self.request("/api/company-profiles").read())["profiles"]
        self.assertEqual([profile["id"] for profile in profiles], ["default", seller_id])
        self.assertEqual(profiles[1]["company_address"], "Second address")
        buyer = {
            "short_name": "BUY", "company_name": "Buyer", "company_address": "Buyer address",
            "bank_account": "",
        }
        response = self.request("/api/suppliers", "POST", body(buyer), headers)
        buyer_id = str(json.loads(response.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, product, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'manual', 10, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute("INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('BL-SALE', 1)")
        fields = {
            "buyer_id": buyer_id, "seller_id": seller_id, "currency": "USD",
            "price_unit": "KG", "unit_price": "1.25", "quantity": "200",
            "delivery_date": "2027-01-10",
            "waybills": [{"bl_number": "BL-SALE", "quantity": "200", "quantity_unit": "KG"}],
        }
        for change in (
            {"currency": "EUR"}, {"price_unit": "TON"}, {"unit_price": "NaN"},
            {"quantity": "0"}, {"delivery_date": "2027-02-30"},
            {"buyer_id": "999"}, {"seller_id": "999"},
        ):
            self.assertEqual(self.request("/api/orders/1/sales", "POST", body({**fields, **change}), headers).code, 400)
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(fields), headers).code, 201)
        self.assertEqual(
            self.request("/api/orders/1/sales", "POST", body({
                **fields, "seller_id": "default", "price_unit": "LB", "currency": "CNY",
                "quantity_unit": "KG",
            }), headers).code, 201
        )
        self.assertEqual(self.request("/api/company-profiles/" + seller_id, "PATCH",
                                      body({**extra, "company_name": "Changed"}), headers).code, 200)
        sales = json.loads(self.request("/api/orders/1/sales").read())["sales"]
        self.assertEqual(len(sales), 2)
        self.assertEqual((sales[0]["seller_name"], sales[0]["price_unit"]), ("Default Seller", "LB"))
        self.assertEqual((sales[1]["seller_name"], sales[1]["buyer_name"], sales[1]["quantity"]), ("Second Seller", "Buyer", "200"))
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request("/api/auth", "POST", body({
            "mode": "register", "username": "other_user", "password": "SecretPass123",
            "confirm_password": "SecretPass123",
        }), headers).code, 201)
        self.assertEqual(self.request("/api/orders/1/sales").code, 404)
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(fields), headers).code, 404)
        self.assertEqual(self.request(f"/api/company-profiles/{seller_id}", "PATCH", body(extra), headers).code, 404)
        self.assertEqual(len(json.loads(self.request("/api/company-profiles").read())["profiles"]), 1)
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(default), headers).code, 200)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (2, 'manual', 10, 1000, 'CIF', '{}', '{}')"""
            )
        self.assertEqual(
            self.request("/api/orders/2/sales", "POST", body({**fields, "seller_id": "default"}), headers).code, 400
        )
        response = self.request("/api/suppliers", "POST", body(buyer), headers)
        other_buyer_id = str(json.loads(response.read())["supplier"]["id"])
        self.assertEqual(
            self.request("/api/orders/2/sales", "POST", body({**fields, "buyer_id": other_buyer_id}), headers).code, 400
        )
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request("/api/auth", "POST", body({
            "mode": "login", "username": "api_test_user", "password": "SecretPass123",
        }), headers).code, 200)
        self.assertEqual(self.request("/api/orders/1", "DELETE").code, 200)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sales").fetchone()[0], 0)

    def test_order_creation_fetches_exchange_rate_and_accepts_manual_fallback(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        supplier = self.request("/api/suppliers", "POST", body({
            "short_name": "S", "company_name": "Supplier",
            "company_address": "Address", "bank_account": "",
        }), headers)
        supplier_id = json.loads(supplier.read())["supplier"]["id"]
        fields = {f"pricing_{name}": "" for name in order_manager.PRICING_FIELDS}
        fields.update({
            "product": "cotton", "benchmark_source": "manual",
            "supplier_id": str(supplier_id), "delivery_date": "2027-01-10",
            "quotation_quotation_date": "2026-12-18",
            "pricing_quantity_tons": "10", "pricing_supplier_quote_usd_per_ton": "1000",
            "pricing_supplier_quote_basis": "CIF",
        })
        with patch.object(outcall_api, "get_usd_cny_rate", return_value=6.7195):
            response = self.request("/api/orders", "POST", body(fields), headers)
        self.assertEqual(response.code, 201)
        order_id = json.loads(response.read())["order"]["id"]
        stored = json.loads(self.request(f"/api/orders/{order_id}").read())["order"]
        self.assertEqual(stored["pricing_inputs"]["fx_cny_per_usd"], "6.7195")
        with patch.object(outcall_api, "get_usd_cny_rate", side_effect=OSError("unavailable")):
            response = self.request("/api/orders", "POST", body(fields), headers)
            self.assertEqual(response.code, 503)
            self.assertEqual(json.loads(response.read())["error"]["code"], "exchange_rate_unavailable")
            response = self.request("/api/orders", "POST", body({
                **fields, "pricing_fx_cny_per_usd": "6.7188",
            }), headers)
        self.assertEqual(response.code, 201)
        order_id = json.loads(response.read())["order"]["id"]
        stored = json.loads(self.request(f"/api/orders/{order_id}").read())["order"]
        self.assertEqual(stored["pricing_inputs"]["fx_cny_per_usd"], "6.7188")

    def test_sale_contract_endpoint_generates_pdf_for_saved_sale(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        profile = {
            "company_name": "Seller", "company_name_zh": "卖方公司",
            "company_address": "Seller Address", "company_address_zh": "卖方地址",
            "foreign_bank_account": "USD Account", "cny_bank_account": "CNY Account",
        }
        self.assertEqual(
            self.request("/api/user-profile", "PATCH", body(profile), headers).code,
            200,
        )
        buyer_response = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Buyer Address", "bank_account": "",
        }), headers)
        buyer_id = json.loads(buyer_response.read())["supplier"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, product, source_quotation_product, benchmark_source,
                    quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis,
                    pricing_inputs, pricing_result, crop_year, length_mm, micronaire,
                    strength_min)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 10, 1000, 'CIF',
                           '{"fx_cny_per_usd": "7.1"}', '{}', '2025/26', 29, 4.2, 28)"""
            )
            connection.execute("INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('BL-1', 1)")
        sale = {
            "buyer_id": str(buyer_id), "seller_id": "default",
            "currency": "USD", "price_currency": "USC", "price_unit": "LB",
            "unit_price": "75", "quantity": "10", "quantity_unit": "MT",
            "delivery_date": "2027-01-10",
            "price_term": "EXW_BONDED", "delivery_place": "SHANGHAI",
            "delivery_place_zh": "上海",
            "waybills": [{"bl_number": "BL-1", "quantity": "10", "quantity_unit": "MT"}],
        }
        for changes in (
            {"price_term": "BAD"}, {"delivery_place": " "},
            {"delivery_place_zh": "{bad}"}, {"delivery_place": "A\nB"},
        ):
            self.assertEqual(self.request(
                "/api/orders/1/sales", "POST", body({**sale, "fx_cny_per_usd": "6.8", **changes}), headers
            ).code, 400)
        incomplete = {key: value for key, value in sale.items() if key != "delivery_place_zh"}
        incomplete["fx_cny_per_usd"] = "6.8"
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(incomplete), headers).code, 400)
        with patch.object(outcall_api, "get_usd_cny_rate", side_effect=OSError("unavailable")):
            response = self.request("/api/orders/1/sales", "POST", body(sale), headers)
        self.assertEqual(response.code, 503)
        self.assertEqual(json.loads(response.read())["error"]["code"], "exchange_rate_unavailable")
        with patch.object(outcall_api, "get_usd_cny_rate", return_value=6.8):
            saved = self.request("/api/orders/1/sales", "POST", body(sale), headers)
        sale_id = json.loads(saved.read())["sale"]["id"]
        listed = json.loads(self.request("/api/orders/1/sales").read())["sales"][0]
        self.assertEqual(listed["fx_cny_per_usd"], "6.8")
        self.assertEqual(listed["price_term_en"], "EXW SHANGHAI BONDED WAREHOUSE")
        self.assertEqual(listed["price_term_zh"], "仓库交货（EXW）上海保税仓库")
        legacy_patch = {key: value for key, value in sale.items()
                        if key not in {"price_term", "delivery_place", "delivery_place_zh"}}
        self.assertEqual(self.request(
            f"/api/orders/1/sales/{sale_id}", "PATCH", body(legacy_patch), headers
        ).code, 200)
        listed = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertEqual(listed["price_term_en"], "EXW SHANGHAI BONDED WAREHOUSE")
        self.assertEqual(listed["fx_cny_per_usd"], "6.8")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE sales SET fx_cny_per_usd = NULL WHERE id = ?", (sale_id,))
            connection.execute("UPDATE orders SET pricing_inputs = '{}' WHERE id = 1")
        response = self.request(f"/api/orders/1/sales/{sale_id}/contract?locale=zh-CN")
        self.assertEqual(response.code, 400)
        self.assertEqual(json.loads(response.read())["error"]["code"], "exchange_rate_required")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE sales SET fx_cny_per_usd = '6.8' WHERE id = ?", (sale_id,))
        response = self.request(f"/api/orders/1/sales/{sale_id}/contract")

        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers.get_content_type(), "application/pdf")
        text = " ".join(
            page.extract_text() or ""
            for page in PdfReader(io.BytesIO(response.read())).pages
        )
        self.assertIn("SUDANESE COTTON SALES CONTRACT", text)
        self.assertIn("卖方公司", text)
        self.assertIn("BL-1", text)
        self.assertIn("6.8", text)
        self.assertIn("EXW SHANGHAI BONDED WAREHOUSE", text)
        self.assertIn("仓库交货（EXW）上海保税仓库", text)
        changed = {**sale, "price_term": "CIF", "delivery_place": "QINGDAO",
                   "delivery_place_zh": "青岛"}
        self.assertEqual(self.request(
            f"/api/orders/1/sales/{sale_id}", "PATCH", body(changed), headers
        ).code, 200)
        listed = json.loads(self.request("/api/orders/1/sales").read())["sales"][0]
        self.assertEqual(listed["price_term_en"], "CIF QINGDAO")
        self.assertEqual(listed["price_term_zh"], "成本、保险费加运费（CIF）青岛")

    def test_sales_weight_conversion_and_legacy_sales(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        profile = {
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(profile), headers).code, 200)
        buyer = {
            "short_name": "BUY", "company_name": "Buyer", "company_address": "Address",
            "bank_account": "",
        }
        result = self.request("/api/suppliers", "POST", body(buyer), headers)
        buyer_id = str(json.loads(result.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 10, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute("INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('BL-SALE', 1)")
        base = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "USD",
            "price_unit": "MT", "unit_price": "100", "quantity": "1",
            "delivery_date": "2027-01-10",
            "waybills": [{"bl_number": "BL-SALE", "quantity": "1", "quantity_unit": "MT"}],
        }
        expected = {
            ("MT", "MT"): "100.00", ("MT", "KG"): "0.10", ("MT", "LB"): "0.05",
            ("KG", "MT"): "100000.00", ("KG", "KG"): "100.00", ("KG", "LB"): "45.36",
            ("LB", "MT"): "220462.26", ("LB", "KG"): "220.46", ("LB", "LB"): "100.00",
        }
        for currency in ("USD", "CNY"):
            for (price_unit, quantity_unit), total in expected.items():
                fields = {
                    **base, "currency": currency, "price_unit": price_unit, "quantity_unit": quantity_unit,
                    "waybills": [{"bl_number": "BL-SALE", "quantity": "1", "quantity_unit": quantity_unit}],
                }
                response = self.request("/api/orders/1/sales", "POST", body(fields), headers)
                self.assertEqual(response.code, 201)
                sale_id = json.loads(response.read())["sale"]["id"]
                sales = json.loads(self.request("/api/orders/1/sales").read())["sales"]
                sale = next(item for item in sales if item["id"] == sale_id)
                self.assertEqual((sale["currency"], sale["quantity_unit"], sale["total_amount"]),
                                 (currency, quantity_unit, total))
        rounded = {**base, "unit_price": "1.005", "quantity_unit": "MT"}
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(rounded), headers).code, 201)
        self.assertEqual(json.loads(self.request("/api/orders/1/sales").read())["sales"][0]["total_amount"], "1.01")
        for invalid in ("", "TON"):
            self.assertEqual(
                self.request("/api/orders/1/sales", "POST", body({**base, "quantity_unit": invalid}), headers).code,
                400,
            )
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(base), headers).code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE sales SET quantity_unit = NULL, total_amount = NULL WHERE id = (SELECT MAX(id) FROM sales)")
            connection.execute("DELETE FROM sale_waybills WHERE sale_id = (SELECT MAX(id) FROM sales)")
        legacy = json.loads(self.request("/api/orders/1/sales").read())["sales"][0]
        self.assertEqual((legacy["quantity_unit"], legacy["total_amount"]), ("MT", "100.00"))
        self.assertEqual(legacy["waybills"], [])

    def test_sale_waybill_allocations_are_validated_and_persisted(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        profile = {
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(profile), headers).code, 200)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            for user_id in (1, 2):
                connection.execute(
                    """INSERT INTO orders
                       (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                        supplier_quote_basis, pricing_inputs, pricing_result)
                       VALUES (?, 'manual', 10, 1000, 'CIF', '{}', '{}')""",
                    (user_id,),
                )
            connection.executemany(
                "INSERT INTO waybills (BL_NUMBER, order_id) VALUES (?, ?)",
                [("BL-1", 1), ("BL-2", 1), ("BL-OTHER", 2)],
            )
        allocations = [
            {"bl_number": "BL-1", "quantity": "0.5", "quantity_unit": "MT"},
            {"bl_number": "BL-2", "quantity": "500", "quantity_unit": "KG"},
        ]
        fields = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "USD",
            "price_unit": "MT", "unit_price": "100", "quantity": "1000",
            "quantity_unit": "KG", "delivery_date": "2027-01-10",
            "waybills": allocations,
        }
        invalid = [
            [allocations[0], allocations[0]],
            [{**allocations[0], "quantity": "0"}, allocations[1]],
            [{**allocations[0], "quantity": "0.500001"}, allocations[1]],
            [{**allocations[0], "quantity_unit": "TON"}, allocations[1]],
            [{**allocations[0], "bl_number": "BL-OTHER"}, allocations[1]],
            [{**allocations[0], "bl_number": "MISSING"}, allocations[1]],
        ]
        for selected in invalid:
            with self.subTest(selected=selected):
                response = self.request(
                    "/api/orders/1/sales", "POST", body({**fields, "waybills": selected}), headers
                )
                self.assertEqual(response.code, 400)
                self.assertEqual(json.loads(response.read())["error"]["code"], "invalid_sale_waybills")
        self.assertEqual(json.loads(self.request("/api/orders/1/sales").read())["sales"], [])
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(fields), headers).code, 201)
        pounds = {
            **fields, "quantity": "453.59237",
            "waybills": [{"bl_number": "BL-1", "quantity": "1000", "quantity_unit": "LB"}],
        }
        self.assertEqual(self.request("/api/orders/1/sales", "POST", body(pounds), headers).code, 201)
        sales = json.loads(self.request("/api/orders/1/sales").read())["sales"]
        self.assertEqual(sales[1]["waybills"], allocations)
        self.assertEqual(sales[0]["waybills"], pounds["waybills"])
        db_manager.update_order(
            1, 1, "cotton", None, None, {}, "manual", "2027-01-10",
            "{}", "{}", 10, 1000, "CIF", "",
        )
        self.assertEqual(json.loads(self.request("/api/orders/1/sales").read())["sales"][1]["waybills"], allocations)
        db_manager.update_waybill(1, 1, "BL-1", {"BL_NUMBER": "BL-NEW"})
        sales = json.loads(self.request("/api/orders/1/sales").read())["sales"]
        self.assertEqual(sales[0]["waybills"][0]["bl_number"], "BL-NEW")
        self.assertEqual(sales[1]["waybills"][0]["bl_number"], "BL-NEW")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE waybills SET BL_NET_WEIGHT = '900', WEIGHT_UNIT = 'KGS' "
                "WHERE BL_NUMBER = 'BL-NEW' AND order_id = 1"
            )
        oversold = {
            **fields,
            "quantity": "100",
            "quantity_unit": "KG",
            "waybills": [{"bl_number": "BL-NEW", "quantity": "100", "quantity_unit": "KG"}],
        }
        oversold_response = self.request(
            "/api/orders/1/sales", "POST", body(oversold), headers
        )
        self.assertEqual(oversold_response.code, 400)
        self.assertEqual(
            json.loads(oversold_response.read())["error"]["code"],
            "insufficient_waybill_stock",
        )
        self.assertEqual(self.request("/api/orders/2/waybills/BL-OTHER", "DELETE").code, 404)
        self.assertEqual(self.request("/api/orders/1/waybills/BL-NEW", "DELETE").code, 200)
        unassigned, reduced = json.loads(self.request("/api/orders/1/sales").read())["sales"]
        self.assertEqual(unassigned["waybills"], [])
        self.assertEqual((unassigned["quantity"], unassigned["total_amount"]), ("453.59237", "45.36"))
        self.assertEqual(reduced["waybills"], allocations[1:])
        self.assertEqual((reduced["quantity"], reduced["quantity_unit"], reduced["total_amount"]),
                         ("500", "KG", "50.00"))
        self.assertEqual(self.request("/api/orders/1", "DELETE").code, 200)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sale_waybills").fetchone()[0], 0)

    def test_sales_edit_delete_and_cent_price_are_owned_and_atomic(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.request("/api/sales").code, 401)
        self.assertEqual(self.register().code, 201)
        profile = {
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "Bank", "cny_bank_account": "",
        }
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(profile), headers).code, 200)
        result = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer", "company_address": "Address",
            "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(result.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 1, 1000, 'CIF', '{"fx_cny_per_usd": "7"}', '{}')"""
            )
            connection.executemany(
                "INSERT INTO waybills (BL_NUMBER, order_id, BL_NET_WEIGHT, WEIGHT_UNIT) "
                "VALUES (?, 1, '1000', 'LB')",
                                   [("BL-1",), ("BL-2",)])
        fields = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "USD",
            "price_currency": "USC", "price_unit": "LB", "unit_price": "100",
            "quantity": "1000", "quantity_unit": "LB", "delivery_date": "2027-01-10",
            "price_term": "CIF", "delivery_place": "QINGDAO", "delivery_place_zh": "青岛",
            "waybills": [{"bl_number": "BL-1", "quantity": "1000", "quantity_unit": "LB"}],
        }
        response = self.request("/api/orders/1/sales", "POST", body(fields), headers)
        self.assertEqual(response.code, 201)
        sale_id = json.loads(response.read())["sale"]["id"]
        path = f"/api/orders/1/sales/{sale_id}"
        estimate = json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"]
        expected = (1000 / 0.45359237 - 1000) * 7 * 0.90718474
        self.assertAlmostEqual(estimate["total_profit_cny"], expected)
        self.assertAlmostEqual(estimate["sold_quantity_tons"], 0.45359237)
        self.assertEqual(estimate["quantity_source"], "waybills")
        self.assertEqual(
            json.loads(self.request("/api/orders").read())["orders"][0]["sales_profit"], estimate
        )
        profit_path = "/api/orders/1/sales-profit-inputs"
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO order_documents
                   (order_id, user_id, document_type, filename, content_type, size_bytes, content)
                   VALUES (1, 1, 'purchase_contract', 'contract.pdf', 'application/pdf', 3, X'706466')"""
            )
            original_order = connection.execute(
                "SELECT quantity_tons, supplier_price_usd_per_ton, pricing_inputs, pricing_result FROM orders WHERE id = 1"
            ).fetchone()
            original_sale = connection.execute(
                "SELECT unit_price, quantity FROM sales WHERE id = ?", (sale_id,)
            ).fetchone()
        for invalid_profit in (
            {"fx_cny_per_usd": "0"}, {"fx_cny_per_usd": "NaN"},
            {"duty_percent": "101"}, {"supplier_quote_usd_per_ton": "1"},
            {"quantity_tons": "999"},
        ):
            self.assertEqual(self.request(profit_path, "PATCH", body(invalid_profit), headers).code, 400)
        self.assertEqual(self.request(profit_path, "PATCH", body({"fx_cny_per_usd": "8"}), headers).code, 200)
        profit_order = json.loads(self.request("/api/orders/1").read())["order"]
        self.assertEqual(profit_order["sales_profit_inputs"], {"fx_cny_per_usd": "8"})
        self.assertAlmostEqual(profit_order["sales_profit"]["total_profit_cny"], expected * 8 / 7)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT quantity_tons, supplier_price_usd_per_ton, pricing_inputs, pricing_result FROM orders WHERE id = 1"
            ).fetchone(), original_order)
            self.assertEqual(connection.execute(
                "SELECT unit_price, quantity FROM sales WHERE id = ?", (sale_id,)
            ).fetchone(), original_sale)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM order_documents WHERE order_id = 1 AND document_type = 'purchase_contract'"
            ).fetchone()[0], 1)
        self.assertEqual(self.request(profit_path, "PATCH", body({}), headers).code, 200)
        self.assertAlmostEqual(
            json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"]["total_profit_cny"],
            expected,
        )
        sale = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertEqual((sale["price_currency"], sale["total_amount"]), ("USC", "1000.00"))
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE users SET company_name = 'Changed' WHERE id = 1")
            connection.execute("UPDATE suppliers SET company_name = 'Changed' WHERE id = ?", (buyer_id,))
            connection.execute(
                "UPDATE waybills SET WAREHOUSE_RECEIPT_JSON = ? WHERE BL_NUMBER = 'BL-1'",
                (json.dumps({"total_net_weight": "900", "weight_unit": "LB"}),),
            )
        estimate = json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"]
        self.assertAlmostEqual(estimate["sold_quantity_tons"], 900 * 0.45359237 / 1000)
        self.assertAlmostEqual(estimate["remaining_quantity_tons"], 1000 * 0.45359237 / 1000)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE waybills SET BL_NET_WEIGHT = NULL WHERE BL_NUMBER = 'BL-2'")
        self.assertEqual(
            json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"],
            {"error": "invalid_weight"},
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE waybills SET BL_NET_WEIGHT = '1000' WHERE BL_NUMBER = 'BL-2'")
        invalid = {**fields, "waybills": [{"bl_number": "BL-2", "quantity": "1", "quantity_unit": "LB"}]}
        self.assertEqual(self.request(path, "PATCH", body(invalid), headers).code, 400)
        self.assertEqual(json.loads(self.request("/api/sales").read())["sales"][0]["waybills"], fields["waybills"])
        updated = {**fields, "unit_price": "125", "waybills": [
            {"bl_number": "BL-2", "quantity": "1000", "quantity_unit": "LB"}
        ]}
        self.assertEqual(self.request(path, "PATCH", body(updated), headers).code, 200)
        estimate = json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"]
        self.assertAlmostEqual(
            estimate["total_profit_cny"],
            (1250 / 0.45359237 - 1000) * 7 * (1900 * 0.45359237 / 1000),
        )
        sale = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertEqual((sale["seller_name"], sale["buyer_name"], sale["total_amount"]),
                         ("Seller", "Buyer", "1250.00"))
        self.assertEqual(sale["waybills"], updated["waybills"])
        self.assertEqual(self.request("/api/orders/1/sales/999", "PATCH", body(fields), headers).code, 404)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request("/api/auth", "POST", body({
            "mode": "register", "username": "sales_other", "password": "SecretPass123",
            "confirm_password": "SecretPass123",
        }), headers).code, 201)
        self.assertEqual(json.loads(self.request("/api/sales").read())["sales"], [])
        self.assertEqual(self.request(profit_path, "PATCH", body({"fx_cny_per_usd": "9"}), headers).code, 404)
        self.assertEqual(self.request(path, "PATCH", body(fields), headers).code, 404)
        self.assertEqual(self.request(path, "DELETE").code, 404)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request("/api/auth", "POST", body({
            "mode": "login", "username": "api_test_user", "password": "SecretPass123",
        }), headers).code, 200)
        self.assertEqual(self.request(path, "DELETE").code, 200)
        self.assertIsNone(json.loads(self.request("/api/orders/1").read())["order"]["sales_profit"])
        self.assertEqual(self.request(path, "DELETE").code, 404)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sale_waybills").fetchone()[0], 0)
        legacy_fields = {key: value for key, value in fields.items() if key != "price_currency"}
        legacy_fields["unit_price"] = "0.123456"
        response = self.request("/api/orders/1/sales", "POST", body(legacy_fields), headers)
        legacy_id = json.loads(response.read())["sale"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE sales SET price_currency = NULL, seller_id = NULL, total_amount = NULL WHERE id = ?",
                (legacy_id,),
            )
        legacy = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertEqual((legacy["price_currency"], legacy["total_amount"]), ("USD", "123.46"))
        legacy_path = f"/api/orders/1/sales/{legacy_id}"
        self.assertEqual(self.request(legacy_path, "PATCH", body({
            **fields, "unit_price": "12.3456",
        }), headers).code, 200)
        saved = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertEqual((saved["price_currency"], saved["total_amount"]), ("USC", "123.46"))

    def test_sale_can_link_multiple_same_product_orders_and_defer_waybills(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        self.assertEqual(self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }), headers).code, 200)
        buyer_response = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer_response.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.executemany(
                """INSERT INTO orders
                   (user_id, product, benchmark_source, quantity_tons,
                    supplier_price_usd_per_ton, supplier_quote_basis,
                    pricing_inputs, pricing_result)
                   VALUES (1, ?, 'manual', 1, 1000, 'CIF', '{}', '{}')""",
                [("Cotton",), ("Cotton",), ("Sesame",)],
            )
            connection.executemany(
                "INSERT INTO waybills (BL_NUMBER, order_id, product) VALUES (?, ?, ?)",
                [("BL-A", 1, "Cotton"), ("BL-B", 2, "Cotton"), ("BL-C", 3, "Sesame")],
            )
        fields = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "USD",
            "price_unit": "MT", "unit_price": "100", "quantity": "2",
            "quantity_unit": "MT", "delivery_date": "2027-01-10",
            "waybills": [
                {"bl_number": "BL-A", "quantity": "1", "quantity_unit": "MT"},
                {"bl_number": "BL-B", "quantity": "1", "quantity_unit": "MT"},
            ],
        }
        response = self.request("/api/orders/1/sales", "POST", body(fields), headers)
        self.assertEqual(response.code, 201)
        sale_id = json.loads(response.read())["sale"]["id"]
        for order_id in (1, 2):
            sale = json.loads(self.request(f"/api/orders/{order_id}/sales").read())["sales"][0]
            self.assertEqual(sale["id"], sale_id)
            self.assertEqual(sale["order_ids"], [1, 2])
        invalid = {
            **fields,
            "waybills": [
                {"bl_number": "BL-A", "quantity": "1", "quantity_unit": "MT"},
                {"bl_number": "BL-C", "quantity": "1", "quantity_unit": "MT"},
            ],
        }
        self.assertEqual(
            self.request(f"/api/orders/1/sales/{sale_id}", "PATCH", body(invalid), headers).code,
            400,
        )
        unassigned = {**fields, "waybills": []}
        response = self.request("/api/orders/1/sales", "POST", body(unassigned), headers)
        self.assertEqual(response.code, 201)
        unassigned_id = json.loads(response.read())["sale"]["id"]
        listed = json.loads(self.request("/api/orders/1/sales").read())["sales"]
        deferred = next(item for item in listed if item["id"] == unassigned_id)
        self.assertEqual(deferred["order_ids"], [1])
        self.assertEqual(deferred["waybills"], [])
        self.assertEqual(json.loads(
            self.request("/api/orders/2/sales").read()
        )["sales"][0]["id"], sale_id)
        self.assertEqual(self.request("/api/orders/1/waybills/BL-A", "DELETE").code, 200)
        remaining = json.loads(self.request("/api/orders/2/sales").read())["sales"][0]
        self.assertEqual((remaining["order_id"], remaining["order_ids"]), (2, [2]))
        self.assertEqual(remaining["total_amount"], "100.00")
        self.assertEqual(json.loads(self.request("/api/orders/1/sales").read())["sales"], [deferred])

    def test_sale_can_be_created_edited_and_deleted_without_an_order(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        self.assertEqual(self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }), headers).code, 200)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        fields = {
            "buyer_id": buyer_id, "seller_id": "default", "product": "Cotton",
            "currency": "USD", "price_unit": "MT", "unit_price": "1500",
            "quantity": "10", "quantity_unit": "MT",
            "delivery_date": "2027-01-10", "waybills": [],
        }
        response = self.request("/api/sales", "POST", body(fields), headers)
        self.assertEqual(response.code, 201)
        sale_id = json.loads(response.read())["sale"]["id"]
        sale = json.loads(self.request("/api/sales").read())["sales"][0]
        self.assertIsNone(sale["order_id"])
        self.assertEqual(sale["order_ids"], [])
        self.assertEqual(sale["waybills"], [])
        self.assertEqual(
            self.request(
                f"/api/sales/{sale_id}", "PATCH",
                body({**fields, "quantity": "12"}), headers,
            ).code,
            200,
        )
        self.assertEqual(
            json.loads(self.request("/api/sales").read())["sales"][0]["quantity"],
            "12",
        )
        self.assertEqual(
            self.request(f"/api/sales/{sale_id}", "DELETE").code,
            200,
        )
        self.assertEqual(json.loads(self.request("/api/sales").read())["sales"], [])

    def test_upload_sale_receipt_recognizes_and_persists_file(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }), headers)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        sale = self.request("/api/sales", "POST", body({
            "buyer_id": buyer_id, "seller_id": "default", "product": "cotton",
            "currency": "CNY", "price_unit": "KG", "unit_price": "2",
            "quantity": "10", "quantity_unit": "KG",
            "delivery_date": "2027-01-10", "waybills": [],
        }), headers)
        sale_id = json.loads(sale.read())["sale"]["id"]
        boundary = "receipt-boundary"
        upload = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="receipt.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
            f"receipt\r\n--{boundary}--\r\n"
        ).encode()
        recognized = {
            "receipt_date": "2026-12-12", "amount": "1200.00",
            "currency": "CNY", "payer": "Buyer",
            "payee": "Seller", "recognized_text": "receipt",
        }
        class PendingThread:
            def __init__(self, target, args, daemon):
                pass
            def start(self):
                pass
        with patch.object(receipt_manager, "analyze_receipt", return_value=recognized), patch.object(
            api_server.threading, "Thread", PendingThread
        ):
            response = self.request(
                f"/api/sales/{sale_id}/receipts", "POST", upload,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(response.code, 202)
        upload = json.loads(response.read())["upload"]
        self.assertEqual(upload["sale_id"], sale_id)
        db_manager.complete_sale_receipt_analysis(upload["id"], 1, recognized)
        confirmed = self.request(
            f"/api/sales/{sale_id}/receipts/{upload['id']}", "PATCH",
            body({key: recognized[key] for key in (
                "receipt_date", "amount", "currency", "payer", "payee"
            )}), headers,
        )
        self.assertEqual(confirmed.code, 200)
        with self.request(f"/api/sales/{sale_id}/receipts/{upload['id']}", "DELETE") as response:
            self.assertEqual(response.code, 404)
        retry = db_manager.create_sale_receipt_upload(1, sale_id, "receipt.pdf", "application/pdf", b"retry")
        db_manager.complete_sale_receipt_analysis(retry["id"], 1, recognized)
        with self.request(f"/api/sales/{sale_id}/receipts/{retry['id']}", "DELETE") as response:
            self.assertEqual(response.code, 200)
        self.assertIsNone(db_manager.get_sale_receipt_upload(retry["id"], 1))
        with self.request(f"/api/uploads/{retry['source_upload_id']}/content") as response:
            self.assertEqual(response.code, 404)
        listed = json.loads(self.request(f"/api/sales/{sale_id}/receipts").read())["receipts"]
        self.assertEqual(listed[0]["source_upload_id"], upload["source_upload_id"])
        file_response = self.request(
            f"/api/uploads/{upload['source_upload_id']}/content?download=1"
        )
        self.assertEqual(file_response.read(), b"receipt")

    def test_receipt_text_parser_extracts_chinese_bank_receipt(self):
        parsed = receipt_manager.parse_receipt_text(
            "银行回单\n交易日期：2026年12月12日\n"
            "付款人：采购商有限公司\n收款人：销售商有限公司\n"
            "收款金额：人民币 12,345.67 元"
        )
        self.assertEqual(parsed, {
            "receipt_date": "2026-12-12",
            "amount": "12345.67",
            "currency": "CNY",
            "payer": "采购商有限公司",
            "payee": "销售商有限公司",
        })
        parsed = receipt_manager.parse_receipt_text(
            "电子回单\n交易日期\n20261212\n币种\n人民币\n"
            "交易金额（元）\n12,345.67\n"
            "付款人名称\n采购商有限公司\n收款人名称\n销售商有限公司"
        )
        self.assertEqual(parsed["receipt_date"], "2026-12-12")
        self.assertEqual(parsed["amount"], "12345.67")
        self.assertEqual(parsed["currency"], "CNY")
        self.assertEqual(parsed["payer"], "采购商有限公司")
        self.assertEqual(parsed["payee"], "销售商有限公司")

    def test_receipt_payment_details_pdf_separates_debit_and_release(self):
        from reportlab.pdfgen.canvas import Canvas

        content = io.BytesIO()
        pdf = Canvas(content, pagesize=A4)
        pdf.setFont("Helvetica", 8)
        for index, cells in enumerate([
            ("Payment Transaction Details",),
            ("Status", "Received After Cutoff Time"),
            ("Debtor Details",),
            ("", "EXAMPLE IMPORT"),
            ("Debit Account", "LIMITED - 12345678 -", "Company Name", "EXAMPLE IMP"),
            ("Payment Details",),
            ("Debit Date", "17/06/2026", "Value Date", "16/06/2026"),
            ("Debit Amount", "USD 12,345.67", "Credit Amount", "EUR 10,200.00"),
            ("Beneficiary Details",),
            ("Nickname", "ABC"),
            ("Name", "ABC EXPORT AND", "Beneficiary Country/Market", "CN"),
            ("", "TRADE CO., LTD"),
            ("Inquired Beneficiary Name", "-"),
        ]):
            for x, value in zip((20, 150, 300, 460), cells):
                pdf.drawString(x, 780 - index * 15, value)
        pdf.showPage()
        pdf.drawString(20, 750, "RELEASED TO BANK Operator 16/06/2026 05:54:05 PM SGT")
        pdf.save()
        result = receipt_manager.analyze_receipt("transfer.PDF", content.getvalue())
        self.assertEqual(result["payer"], "EXAMPLE IMPORT LIMITED")
        self.assertEqual(result["payee"], "ABC EXPORT AND TRADE CO., LTD")
        self.assertEqual((result["amount"], result["currency"]), ("12345.67", "USD"))
        self.assertEqual(result["receipt_date"], "2026-06-17")
        self.assertEqual(result["value_date"], "2026-06-16")
        self.assertEqual(result["payment_status"], "Received After Cutoff Time")
        self.assertEqual(result["released_to_bank_raw"], "16/06/2026 05:54:05 PM SGT")
        self.assertNotIn("receipt_time", result)

    def test_receipt_payment_details_values_before_labels(self):
        result = receipt_manager.parse_receipt_text(
            "Payment Transaction Details\nDebtor Details\nEXAMPLE IMPORT\nLIMITED - 12345678 -\n"
            "BANK - CN - USD\nDebit Account EXAMPLE IMPCompany Name\nPayment Details\n"
            "USD 123.40Debit Amount Credit Amount USD 123.40\n17/06/2026Debit Date Value Date 16/06/2026\n"
            "Beneficiary Details\nName Beneficiary Country/Market CN\nABC\nABC EXPORT\nTRADE LTD\n"
            "Inquired Beneficiary Name -"
        )
        self.assertEqual(result["payer"], "EXAMPLE IMPORT LIMITED")
        self.assertEqual(result["payee"], "ABC EXPORT TRADE LTD")
        self.assertEqual((result["amount"], result["receipt_date"]), ("123.40", "2026-06-17"))

    def test_receipt_transaction_time_and_currency_take_priority(self):
        parsed = receipt_manager.parse_receipt_text(
            "打印时间：2026-06-01 09:11:12\n交易日期：2026-05-3113:07:04\n"
            "手续费：人民币7.50\n付款金额：美元 1,234.50\n余额：9000.00元"
        )
        self.assertEqual(parsed["receipt_date"], "2026-05-31")
        self.assertEqual(parsed["receipt_time"], "13:07:04")
        self.assertEqual(parsed["currency"], "USD")
        self.assertEqual(parsed["amount"], "1234.50")

    def test_receipt_rejects_account_labels_and_reads_lowercase_amount(self):
        parsed = receipt_manager.parse_receipt_text(
            "付款方\n付款账户\n收款方\n收款账户\n金额：(大写)壹佰元整\n(小写)￥100.00\n手续费：7.50"
        )
        self.assertEqual((parsed["payer"], parsed["payee"]), ("", ""))
        self.assertEqual((parsed["amount"], parsed["currency"]), ("100.00", "CNY"))
        parsed = receipt_manager.parse_receipt_text("付款方：*甲 收款方：乙方 交易金额：100.00元")
        self.assertEqual((parsed["payer"], parsed["payee"], parsed["amount"]), ("*甲", "乙方", "100.00"))

    def test_receipt_columns_join_wrapped_names_and_pick_amount_by_position(self):
        items = [
            {"text": text, "bbox": [x, y, x + 30, y + h]}
            for text, x, y, h in (
                ("全称", 50, 20, 27), ("甲方国际", 100, 16, 17),
                ("全称", 250, 20, 27), ("乙方电子", 300, 16, 17),
                ("贸易有限公司", 100, 31, 18), ("商务有限公司", 299, 31, 18),
                ("付款人", 10, 60, 20), ("账号", 50, 60, 20),
                ("收款人", 210, 60, 20), ("账号", 250, 60, 20),
                ("金额（小写）", 50, 110, 20), ("金额（大写）", 250, 110, 20),
                ("壹佰元整", 300, 110, 20), ("100.00", 100, 111, 20),
            )
        ]
        text = "\n".join(item["text"] for item in items)
        with patch("docs_analysis.image_analysis.extract_receipt_ocr_data",
                   return_value={"text": text, "pages": [{"items": items}]}):
            result = receipt_manager.analyze_receipt("receipt.png", b"image")
        self.assertEqual(result["payer"], "甲方国际贸易有限公司")
        self.assertEqual(result["payee"], "乙方电子商务有限公司")
        self.assertEqual(result["amount"], "100.00")
        self.assertEqual(result["recognized_text"], text)

    def test_receipt_validation_defaults_cny_rate_and_accepts_manual_rates(self):
        fields = {
            "receipt_date": "2026-12-12", "amount": "900",
            "currency": "CNY", "payer": "Buyer", "payee": "Seller",
        }
        payment = receipt_manager.validate_receipt_fields(
            fields, default_exchange_rate="6.7", include_exchange_rate=True
        )
        self.assertEqual(payment["exchange_rate"], "6.7")
        fields["currency"] = "EUR"
        self.assertIsNone(receipt_manager.validate_receipt_fields(
            fields, include_exchange_rate=True
        )["exchange_rate"])
        fields["exchange_rate"] = "0.92"
        self.assertEqual(
            receipt_manager.validate_receipt_fields(
                fields, include_exchange_rate=True
            )["exchange_rate"], "0.92"
        )

    def test_order_payment_upload_is_reviewed_before_saved(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons,
                    supplier_price_usd_per_ton, supplier_quote_basis,
                    pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 1, 1000, 'CIF',
                           '{"fx_cny_per_usd": "6.7"}', '{}')"""
            )
        boundary = "payment-boundary"
        upload = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="payment.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
            f"payment\r\n--{boundary}--\r\n"
        ).encode()
        class PendingThread:
            def __init__(self, target, args, daemon):
                pass
            def start(self):
                pass
        with patch.object(api_server.threading, "Thread", PendingThread):
            response = self.request(
                "/api/orders/1/payments", "POST", upload,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(response.code, 202)
        upload_id = json.loads(response.read())["upload"]["id"]
        analysis = {
            "receipt_date": "2026-12-12", "amount": "900",
            "currency": "CNY", "payer": "Seller", "payee": "Supplier",
            "recognized_text": "payment",
        }
        db_manager.complete_order_payment_analysis(upload_id, 1, analysis)
        response = self.request(
            f"/api/orders/1/payments/{upload_id}", "PATCH",
            body({key: analysis[key] for key in (
                "receipt_date", "amount", "currency", "payer", "payee"
            )}), headers,
        )
        self.assertEqual(response.code, 200)
        listed = json.loads(self.request("/api/orders/1/payments").read())
        self.assertEqual(listed["payments"][0]["amount"], 900)
        self.assertEqual(listed["payments"][0]["exchange_rate"], 6.7)
        self.assertEqual(listed["payments"][0]["order_id"], 1)
        with self.request(f"/api/orders/1/payments/{upload_id}", "DELETE") as response:
            self.assertEqual(response.code, 404)
        retry = db_manager.create_order_payment_upload(1, 1, "payment.pdf", "application/pdf", b"retry")
        with self.request(f"/api/orders/2/payments/{retry['id']}", "DELETE") as response:
            self.assertEqual(response.code, 404)
        with self.request(f"/api/orders/1/payments/{retry['id']}", "DELETE") as response:
            self.assertEqual(response.code, 200)
        self.assertEqual(db_manager.complete_order_payment_analysis(retry["id"], 1, analysis), 0)
        with self.request(f"/api/uploads/{retry['source_upload_id']}/content") as response:
            self.assertEqual(response.code, 404)
        failed = db_manager.create_order_payment_upload(1, 1, "payment.pdf", "application/pdf", b"bad")
        with patch.object(receipt_manager, "analyze_receipt", side_effect=ValueError("OCR failed")), \
                self.assertLogs(level="ERROR"):
            api_server.analyze_order_payment_upload(1, failed["id"])
        self.assertIsNone(db_manager.get_order_payment_upload(failed["id"], 1))
        with self.request(f"/api/uploads/{failed['source_upload_id']}/content") as response:
            self.assertEqual(response.code, 404)
        stale = db_manager.create_order_payment_upload(1, 1, "payment.pdf", "application/pdf", b"stale")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE order_payment_uploads SET created_at = datetime('now', '-2 days')")
        db_manager.purge_abandoned_financial_uploads()
        self.assertIsNone(db_manager.get_order_payment_upload(stale["id"], 1))
        self.assertEqual(db_manager.get_order_payment_upload(upload_id, 1)["content"], b"payment")

    def test_scanned_pdf_receipt_falls_back_to_ocr_for_editable_result(self):
        with patch("docs_analysis.pdf_analysis.extract_pdf_text", return_value=(1, "")), patch(
            "docs_analysis.image_analysis.extract_receipt_ocr_data",
            return_value={"text": "银行回单\n交易日期：2026-12-12\n付款人：Buyer\n收款人：Seller"},
        ):
            result = receipt_manager.analyze_receipt("receipt.pdf", b"pdf")
        self.assertEqual(result["receipt_date"], "2026-12-12")
        self.assertEqual(result["payer"], "Buyer")
        self.assertEqual(result["payee"], "Seller")
        self.assertEqual(result["amount"], "")

    def test_sales_columns_migrate_legacy_database(self):
        with closing(sqlite3.connect(":memory:")) as connection, connection:
            connection.execute(
                "CREATE TABLE sales (id INTEGER PRIMARY KEY, order_id INTEGER, price_unit TEXT, quantity TEXT)"
            )
            connection.execute("INSERT INTO sales VALUES (1, 9, 'LB', '10')")
            db_manager.initialize_sales(connection)
            db_manager.initialize_sales(connection)
            self.assertEqual(
                connection.execute(
                    "SELECT price_unit, quantity, quantity_unit, total_amount, price_currency, seller_id, "
                    "price_term, delivery_place, delivery_place_zh FROM sales"
                ).fetchone(),
                ("LB", "10", None, None, None, None, None, None, None),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT sale_id, order_id FROM sale_orders"
                ).fetchall(),
                [(1, 9)],
            )

    def test_auth_manager_preserves_login_and_logout_api_behavior(self):
        self.assertEqual(self.register().code, 201)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)

        credentials = {
            "mode": "login",
            "username": "api_test_user",
            "password": "SecretPass123",
        }
        invalid_login = self.request(
            "/api/auth",
            "POST",
            json.dumps({**credentials, "password": "WrongPass123"}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(invalid_login.code, 401)
        self.assertEqual(
            json.loads(invalid_login.read())["error"]["code"],
            "invalid_credentials",
        )

        login = self.request(
            "/api/auth",
            "POST",
            json.dumps(credentials).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(login.code, 200)
        self.assertEqual(json.loads(login.read())["user"]["username"], "api_test_user")
        self.assertTrue(json.loads(self.request("/api/session").read())["authenticated"])

    def test_chinese_company_profile_fields_round_trip_and_legacy_updates(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        base = {
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }
        chinese = {"company_name_zh": "中文公司", "company_address_zh": "中文地址"}
        self.assertEqual(
            self.request("/api/user-profile", "PATCH", body({**base, **chinese}), headers).code, 200
        )
        response = self.request("/api/company-profiles", "POST", body({**base, **chinese}), headers)
        self.assertEqual(response.code, 201)
        profile_path = f"/api/company-profiles/{json.loads(response.read())['id']}"
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(base), headers).code, 200)
        self.assertEqual(self.request(profile_path, "PATCH", body(base), headers).code, 200)
        default = json.loads(self.request("/api/user-profile").read())["profile"]
        profiles = json.loads(self.request("/api/company-profiles").read())["profiles"]
        for profile in (default, *profiles):
            for key, value in chinese.items():
                self.assertEqual(profile[key], value)
        self.assertEqual(
            self.request(profile_path, "PATCH", body({**base, "company_name_zh": ""}), headers).code, 200
        )
        saved = json.loads(self.request("/api/company-profiles").read())["profiles"][1]
        self.assertEqual(saved["company_name_zh"], "")
        self.assertEqual(saved["company_address_zh"], "中文地址")
        for path, method in (("/api/user-profile", "PATCH"), (profile_path, "PATCH")):
            self.assertEqual(
                self.request(path, method, body({**base, "company_address_zh": "x" * 2001}), headers).code,
                400,
            )

    def test_user_profile_and_password_can_be_updated(self):
        headers = {"Content-Type": "application/json"}
        self.assertEqual(self.request("/api/user-profile").code, 401)
        self.assertEqual(self.register().code, 201)
        profile = json.loads(self.request("/api/user-profile").read())["profile"]
        self.assertEqual(profile["username"], "api_test_user")
        self.assertIsNone(profile["company_name"])
        values = {
            "company_name": "Sudan Cotton Trading Ltd.",
            "company_address": "Shanghai, China",
            "foreign_bank_account": "Bank / SWIFT / USD 123456",
            "cny_bank_account": "Bank / CNY 654321",
        }
        response = self.request(
            "/api/user-profile",
            "PATCH",
            json.dumps(values).encode(),
            headers,
        )
        self.assertEqual(response.code, 200)
        self.assertEqual(
            {
                key: value
                for key, value in json.loads(
                    self.request("/api/user-profile").read()
                )["profile"].items()
                if key in values
            },
            values,
        )
        invalid_password = {
            "current_password": "WrongPass123",
            "new_password": "NewSecretPass456",
            "confirm_password": "NewSecretPass456",
        }
        self.assertEqual(
            self.request(
                "/api/user-password",
                "PATCH",
                json.dumps(invalid_password).encode(),
                headers,
            ).code,
            401,
        )
        password = {
            **invalid_password,
            "current_password": "SecretPass123",
        }
        self.assertEqual(
            self.request(
                "/api/user-password",
                "PATCH",
                json.dumps(password).encode(),
                headers,
            ).code,
            200,
        )
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        old_login = {
            "mode": "login",
            "username": "api_test_user",
            "password": "SecretPass123",
        }
        self.assertEqual(
            self.request(
                "/api/auth",
                "POST",
                json.dumps(old_login).encode(),
                headers,
            ).code,
            401,
        )
        self.assertEqual(
            self.request(
                "/api/auth",
                "POST",
                json.dumps(
                    {**old_login, "password": "NewSecretPass456"}
                ).encode(),
                headers,
            ).code,
            200,
        )

    def test_user_mail_address_is_editable_and_isolated(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()

        def patch_profile(values):
            with closing(self.request("/api/user-profile", "PATCH", body(values), headers)) as response:
                return response.code

        def verify_status(values):
            with closing(self.request("/api/mail-verification", "POST", body(values), headers)) as response:
                return response.code

        self.assertEqual(patch_profile({"mail_address": "a@example.com"}), 401)
        self.assertEqual(self.register().code, 201)
        self.assertIsNone(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"])
        company = {
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }
        self.assertEqual(patch_profile(company), 200)
        self.assertEqual(patch_profile({"mail_address": "user@example.com"}), 400)
        with patch.object(mail_manager, "send_verification_code") as send:
            response = self.request("/api/mail-verification", "POST", body({"mail_address": "  user@example.com  "}), headers)
            self.assertEqual(response.code, 200)
            address, code = send.call_args.args
            self.assertEqual(address, "user@example.com")
            pending = json.loads(self.request("/api/user-profile").read())["profile"]
            self.assertIsNone(pending["mail_address"])
            self.assertEqual(pending["pending_mail_address"], "user@example.com")
            with closing(self.request("/api/mail-verification/confirm", "POST", body({"code": "wrong"}), headers)) as response:
                self.assertEqual(response.code, 400)
            self.assertEqual(self.request("/api/mail-verification/confirm", "POST", body({"code": code}), headers).code, 200)
        saved = json.loads(self.request("/api/user-profile").read())["profile"]
        self.assertEqual(saved["mail_address"], "user@example.com")
        self.assertTrue(saved["mail_address_verified"])
        self.assertEqual(saved["company_name"], "Seller")
        self.assertEqual(patch_profile(company), 200)
        self.assertEqual(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"], "user@example.com")
        for invalid in ("not-an-address", "a@b@c", "a@b c", "a" * 253 + "@b"):
            self.assertEqual(verify_status({"mail_address": invalid}), 400)
        self.assertEqual(patch_profile({"mail_address": "x@example.com", "company_name": "Partial"}), 400)
        self.assertEqual(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"], "user@example.com")
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        other = {"mode": "register", "username": "mail_other", "password": "SecretPass123", "confirm_password": "SecretPass123"}
        self.assertEqual(self.request("/api/auth", "POST", body(other), headers).code, 201)
        self.assertIsNone(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"])
        with patch.object(mail_manager, "send_verification_code") as send:
            self.assertEqual(self.request("/api/mail-verification", "POST", body({"mail_address": "other@example.com"}), headers).code, 200)
            self.assertEqual(self.request("/api/mail-verification/confirm", "POST", body({"code": send.call_args.args[1]}), headers).code, 200)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        login = {"mode": "login", "username": "api_test_user", "password": "SecretPass123"}
        self.assertEqual(self.request("/api/auth", "POST", body(login), headers).code, 200)
        self.assertEqual(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"], "user@example.com")
        self.assertEqual(patch_profile({"mail_address": ""}), 200)
        self.assertIsNone(json.loads(self.request("/api/user-profile").read())["profile"]["mail_address"])

    def test_mail_read_key_view_requires_separate_email_code(self):
        headers = {"Content-Type": "application/json"}

        def post(path, fields):
            with closing(self.request(path, "POST", json.dumps(fields).encode(), headers)) as response:
                return response.code, json.loads(response.read()), response.headers.get("Cache-Control")

        self.assertEqual(post("/api/mail-reading-key", {})[0], 401)
        self.assertEqual(self.register().code, 201)
        self.assertEqual(post("/api/mail-reading-key", {})[0], 409)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as c, c:
            c.execute("UPDATE users SET mail_address='key@example.com', mail_address_verified=1 WHERE id=1")
            db_manager.initialize_mail_tables(c)
            key = c.execute("SELECT mail_read_key FROM users WHERE id=1").fetchone()[0]
        profile = json.loads(self.request("/api/user-profile").read())
        self.assertNotIn("mail_read_key", profile["profile"])
        self.assertNotIn(key, json.dumps(profile))
        self.assertEqual(post("/api/mail-reading-key", {"mail_address": "attacker@example.com"})[0], 400)
        with patch.object(mail_manager, "send_verification_code") as send:
            status, data, _ = post("/api/mail-reading-key", {})
        self.assertEqual(status, 200)
        self.assertNotIn(key, json.dumps(data))
        self.assertEqual(send.call_args.args[0], "key@example.com")
        self.assertEqual(send.call_args.kwargs, {"purpose": "key_view"})
        code = send.call_args.args[1]
        self.assertEqual(post("/api/mail-reading-key/reveal", {"code": "wrong"})[0], 400)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(post("/api/auth", {
            "mode": "register", "username": "other_key_user", "password": "SecretPass123",
            "confirm_password": "SecretPass123",
        })[0], 201)
        self.assertEqual(post("/api/mail-reading-key/reveal", {"code": code})[0], 400)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(post("/api/auth", {
            "mode": "login", "username": "api_test_user", "password": "SecretPass123",
        })[0], 200)
        status, data, cache = post("/api/mail-reading-key/reveal", {"code": code})
        self.assertEqual((status, data, cache), (200, {"mail_read_key": key}, "no-store"))
        self.assertEqual(post("/api/mail-reading-key/reveal", {"code": code})[0], 400)
        message = EmailMessage()
        message["From"] = "key@example.com"
        message["Subject"] = key
        message.set_content("body " + key)
        mail_server.save_message(db_manager.DATABASE_PATH, "inbox", "1", "1", message.as_bytes())
        self.assertNotIn(key, self.request("/api/mail").read().decode())
        self.assertNotIn(key, self.request("/api/mail/1").read().decode())

    def test_mail_attachment_routes_and_atomic_order_creation(self):
        headers = {"Content-Type": "application/json"}
        post = lambda path, fields: self.request(path, "POST", json.dumps(fields).encode(), headers)
        endpoint = "/api/mail/1/attachments/1"
        self.assertEqual(post(endpoint + "/associate", {"order_id": 1, "bl_number": "BL-1"}).code, 401)
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE users SET mail_address='sender@example.com', mail_address_verified=1 WHERE id=1")
            connection.execute(
                """INSERT INTO suppliers (id, user_id, short_name, company_name, company_address)
                   VALUES (1, 1, 'supplier', 'Supplier', 'Address')"""
            )
            db_manager.initialize_mail_tables(connection)
            read_key = connection.execute("SELECT mail_read_key FROM users WHERE id=1").fetchone()[0]
        message = EmailMessage()
        message["From"] = "sender@example.com"
        message.set_content("body\n" + read_key)
        message.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="bl.pdf")
        mail_server.save_message(db_manager.DATABASE_PATH, "inbox@example.com", "1", "1", message.as_bytes())
        analysis = {"category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-MAIL"}}
        with patch.object(mail_attachments, "analyze", return_value=(analysis, [])):
            mail_attachments.process_one(db_manager.DATABASE_PATH, 1)
        self.assertEqual(post(endpoint + "/associate", {"order_id": True, "bl_number": "BL-MAIL"}).code, 400)
        self.assertEqual(post(endpoint + "/associate", {"order_id": "9", "bl_number": "BL-MAIL"}).code, 404)
        with patch.object(api_server.threading, "Thread") as thread:
            self.assertEqual(post(endpoint + "/retry", {}).code, 200)
            thread.return_value.start.assert_called_once()
        with patch.object(mail_attachments, "analyze", return_value=(analysis, [])):
            mail_attachments.process_one(db_manager.DATABASE_PATH, 1)
        fields = {f"pricing_{name}": "" for name in order_manager.PRICING_FIELDS}
        fields.update({
            "pricing_quantity_tons": "10", "pricing_supplier_quote_usd_per_ton": "1000",
            "pricing_supplier_quote_basis": "CIF", "supplier_id": "1",
            "benchmark_source": "manual", "delivery_date": "2026-12-30",
            "quotation_quotation_date": "2026-12-12", "mail_attachment_id": "1",
        })
        created = post("/api/orders", fields)
        self.assertEqual(created.code, 201)
        order_id = json.loads(created.read())["order"]["id"]
        duplicate = post("/api/orders", fields)
        self.assertEqual(duplicate.code, 201)
        self.assertEqual(json.loads(duplicate.read())["order"]["id"], order_id)
        self.assertEqual(post(endpoint + "/associate", {"order_id": str(order_id), "bl_number": "BL-MAIL"}).code, 200)
        self.assertEqual(post(endpoint + "/retry", {}).code, 409)
        self.assertEqual(post("/api/mail/2/attachments/1/associate", {"order_id": str(order_id), "bl_number": "BL-MAIL"}).code, 404)
        docs = json.loads(self.request(f"/api/orders/{order_id}/documents").read())
        self.assertEqual(len(docs["related_documents"]), 1)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        other = {"mode": "register", "username": "mail_other_owner", "password": "SecretPass123", "confirm_password": "SecretPass123"}
        self.assertEqual(post("/api/auth", other).code, 201)
        self.assertEqual(post(endpoint + "/associate", {"order_id": str(order_id), "bl_number": "BL-MAIL"}).code, 404)
        self.assertEqual(post("/api/orders", fields).code, 400)

    def test_mail_bill_can_link_to_existing_order_without_waybill(self):
        headers = {"Content-Type": "application/json"}
        post = lambda path, fields: self.request(path, "POST", json.dumps(fields).encode(), headers)
        review = "/api/mail/1/attachments/1/analysis"
        self.assertEqual(self.request(review).code, 401)
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE users SET mail_address='sender@example.com', mail_address_verified=1 WHERE id=1")
            db_manager.initialize_mail_tables(connection)
            key = connection.execute("SELECT mail_read_key FROM users WHERE id=1").fetchone()[0]
            connection.execute(
                """INSERT INTO orders (user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 10, 1000, 'CIF', '{}', '{}')"""
            )
        message = EmailMessage()
        message["From"] = "sender@example.com"
        message.set_content("body\n" + key)
        message.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="bl.pdf")
        mail_server.save_message(db_manager.DATABASE_PATH, "inbox", "1", "1", message.as_bytes())
        analysis = {"category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-NEW"}}
        with patch.object(mail_attachments, "analyze", return_value=(analysis, [])):
            mail_attachments.process_one(db_manager.DATABASE_PATH, 1)
        self.assertEqual(self.request("/api/mail/2/attachments/1/analysis").code, 404)
        reviewed = json.loads(self.request(review).read())["analysis"]
        reviewed["fields"]["BL_NUMBER"] = "BL-CORRECTED"
        reviewed["fields"]["BL_NET_WEIGHT"] = "18000"
        payload = {"revision": reviewed["revision"], "fields": reviewed["fields"], "warehouse_receipt": {}}
        self.assertEqual(post(review, payload).code, 200)
        self.assertEqual(post(review, payload).code, 409)
        endpoint = "/api/mail/1/attachments/1/associate"
        self.assertEqual(post(endpoint, {"order_id": "1", "bl_number": "FORGED"}).code, 409)
        self.assertEqual(post(endpoint, {"order_id": "2"}).code, 404)
        self.assertEqual(post(endpoint, {"order_id": "1"}).code, 200)
        self.assertEqual(post(endpoint, {"order_id": "1"}).code, 200)
        documents = json.loads(self.request("/api/orders/1/documents").read())["related_documents"]
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["category"], "bill_of_lading")
        self.assertEqual(self.request(review).code, 409)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER='BL-CORRECTED' AND order_id=1"
            ).fetchone()[0], "18000")
            self.assertEqual(connection.execute("SELECT count(*) FROM waybill_documents").fetchone()[0], 1)

    def test_mail_access_requires_verified_matching_sender(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()

        def status(path, method="GET", data=None):
            with closing(self.request(path, method, body(data) if data is not None else None, headers)) as response:
                return response.code

        message = EmailMessage()
        message["From"] = "Example Sender <sender@EXAMPLE.com>"
        message["Subject"] = "A message"
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "INSERT INTO users (username, password_salt, password_hash, mail_address, mail_address_verified) VALUES ('temporary_sender', X'01', X'02', 'sender@example.com', 1)"
            )
            db_manager.initialize_mail_tables(connection)
            read_key = connection.execute("SELECT mail_read_key FROM users WHERE username='temporary_sender'").fetchone()[0]
        message.set_content("private body\n" + read_key)
        message.add_attachment(b"private attachment", maintype="text", subtype="plain", filename="file.txt")
        mail_server.save_message(db_manager.DATABASE_PATH, "inbox@example.com", "1", "1", message.as_bytes())
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("DELETE FROM users WHERE username = 'temporary_sender'")
            connection.execute("UPDATE received_emails SET sender_address = NULL")
            db_manager.initialize_mail_tables(connection)
            connection.execute("UPDATE received_emails SET sender_address = 'sender@EXAMPLE.com'")
            db_manager.initialize_mail_tables(connection)
            email_id = connection.execute("SELECT id FROM received_emails").fetchone()[0]
            attachment_id = connection.execute("SELECT id FROM received_email_attachments").fetchone()[0]
        self.assertEqual(status("/api/mail"), 401)
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """UPDATE received_email_attachments SET owner_user_id =
                   (SELECT id FROM users WHERE username = 'api_test_user')"""
            )
        self.assertEqual(json.loads(self.request("/api/mail").read())["emails"], [])
        self.assertEqual(status(f"/api/mail/{email_id}"), 404)
        with patch.object(mail_manager, "send_verification_code") as send:
            self.assertEqual(self.request("/api/mail-verification", "POST", body({"mail_address": "sender@example.com"}), headers).code, 200)
            self.assertEqual(self.request("/api/mail-verification/confirm", "POST", body({"code": send.call_args.args[1]}), headers).code, 200)
        emails = json.loads(self.request("/api/mail").read())["emails"]
        self.assertEqual([item["id"] for item in emails], [email_id])
        self.assertEqual(emails[0]["attachment_count"], 1)
        detail = json.loads(self.request(f"/api/mail/{email_id}").read())["email"]
        self.assertIn("private body", detail["body"])
        self.assertEqual(detail["attachments"][0]["id"], attachment_id)
        self.assertEqual(self.request(f"/api/mail/{email_id}/attachments/{attachment_id}").read(), b"private attachment")
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        other = {"mode": "register", "username": "other_mail_user", "password": "SecretPass123", "confirm_password": "SecretPass123"}
        self.assertEqual(self.request("/api/auth", "POST", body(other), headers).code, 201)
        self.assertEqual(json.loads(self.request("/api/mail").read())["emails"], [])
        self.assertEqual(status(f"/api/mail/{email_id}"), 404)
        self.assertEqual(status(f"/api/mail/{email_id}/attachments/{attachment_id}"), 404)
        with patch.object(mail_manager, "send_verification_code") as send, patch.object(mail_manager, "SEND_COOLDOWN", 0):
            self.assertEqual(self.request("/api/mail-verification", "POST", body({"mail_address": "SENDER@example.com"}), headers).code, 200)
            self.assertEqual(status("/api/mail-verification/confirm", "POST", {"code": send.call_args.args[1]}), 409)
        self.assertEqual(json.loads(self.request("/api/mail").read())["emails"], [])

    def test_pdf_shipping_document_classification(self):
        analysis = pdf_analysis.analyze_shipping_document_text(
            """BILL OF LADING
B/L No.: BL2026-001
Vessel: MV COTTON STAR
Port of Loading: Port Sudan
Port of Discharge: Qingdao
Consignee: Buyer Company Ltd.
"""
        )
        self.assertEqual(analysis["category"], "bill_of_lading")
        self.assertTrue(analysis["matched"])
        self.assertEqual(analysis["fields"]["document_number"], "BL2026-001")
        self.assertEqual(analysis["fields"]["port_of_loading"], "Port Sudan")
        waybill_text = pdf_analysis.analyze_shipping_document_text(
            """BILL OF LADING
B/L No: BL-2026-777
Gross Weight: 100000 KGS
Net Weight: 98500 KGS
Departure Date: 2026-11-02
Arrival Date: 2026-12-03
No. of Packages: 480 BALES
Voyage No: V777
Invoice No: INV-77
Invoice Date: 2026-10-20
"""
        )
        self.assertEqual(waybill_text["waybill"]["BL_NUMBER"], "BL-2026-777")
        self.assertEqual(waybill_text["waybill"]["BL_NET_WEIGHT"], "98500")
        self.assertEqual(waybill_text["waybill"]["GROSS_WEIGHT"], "100000")
        self.assertEqual(waybill_text["waybill"]["PACK_UNIT"], "BALES")
        combined_weight = pdf_analysis.analyze_shipping_document_text(
            """BILL OF LADING
Gross/Net Weight: 120000/98500 KGS
"""
        )["waybill"]
        self.assertEqual(combined_weight["GROSS_WEIGHT"], "120000")
        self.assertEqual(combined_weight["BL_NET_WEIGHT"], "98500")
        self.assertEqual(combined_weight["WEIGHT_UNIT"], "KGS")
        for heading in ("FUMIGATION CERTIFICATE", "CERTIFICATE OF FUMIGATION", "熏蒸证"):
            result = pdf_analysis.analyze_shipping_document_text(
                f"{heading}\nB/L No: BL-2026-777"
            )
            self.assertEqual(result["category"], "fumigation_certificate")
            self.assertEqual(result["fields"]["BL_NUMBER"], "BL-2026-777")

    def test_phytosanitary_mixed_pdf_and_dotted_bl_number(self):
        analysis = pdf_analysis.analyze_shipping_document_text(
            "Plant Quarantine Form No. 1\nPhytosanitary Certificate\n"
            "B/L.NO.BL987654\nNO:0123456/PQ\n"
            "FUMIGATION CERTIFICATE\nNO:0987654/PQ"
        )
        self.assertEqual(analysis["category"], "phytosanitary_certificate")
        self.assertEqual(analysis["fields"]["BL_NUMBER"], "BL987654")
        fumigation = pdf_analysis.analyze_shipping_document_text(
            "FUMIGATION CERTIFICATE\nPhytosanitary requirements apply"
        )
        self.assertEqual(fumigation["category"], "fumigation_certificate")

    def test_bill_heading_beats_certificate_mentions_in_body(self):
        result = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nB/L No: BL-12345\n"
            "A phytosanitary certificate is required for this shipment.\n"
            "A certificate of origin must be presented."
        )
        self.assertEqual(result["category"], "bill_of_lading")
        self.assertEqual(result["fields"]["BL_NUMBER"], "BL-12345")
        origin = pdf_analysis.analyze_shipping_document_text(
            "CERTIFICATE OF ORIGIN\nA phytosanitary certificate is required."
        )
        self.assertEqual(origin["category"], "certificate_of_origin")

    def test_unlabeled_ocr_bill_number_is_only_a_suggestion(self):
        result = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING NUMBER\nSHIPPING DOCUMENT\nBILL OF LADING\n"
            "NO ORIGINAL DOCUMENTS ISSUED\nABC1234567\nOTHER-TEXT\nCONSIGNEE"
        )
        self.assertNotIn("BL_NUMBER", result["fields"])
        self.assertEqual(result["suggested_fields"]["BL_NUMBER"], "ABC1234567")
        self.assertEqual(result["waybill"]["BL_NUMBER"], "")
        ambiguous = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING NUMBER\nABC1234567\nXYZ9876543\nCONSIGNEE"
        )
        self.assertNotIn("BL_NUMBER", ambiguous.get("suggested_fields", {}))
        unrelated = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING NUMBER\nBOOKING NUMBER\nABC1234567\nCONSIGNEE"
        )
        self.assertNotIn("BL_NUMBER", unrelated.get("suggested_fields", {}))
        explicit = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nB/L No: BL-12345"
        )
        self.assertNotIn("BL_NUMBER", explicit.get("suggested_fields", {}))

    def test_split_labels_and_layout_cells_fill_missing_shipping_fields(self):
        text = (
            "BILL OF LADING NUMBER\nPSN0116980\n"
            "NET WEIGHT\n10O,0OO KGS\n"
            "PACKAGES\n550\nWEIGHT UNIT\nKGS"
        )
        table = {"rows": [
            {"cells": [
                {"text": "BILL OF LADING NUMBER"},
                {"text": "PSN0116980"},
            ]},
            {"cells": [
                {"text": "PORT OF LOADING"},
                {"text": "PORT SUDAN"},
            ]},
        ]}
        result = pdf_analysis.analyze_shipping_document_text(text, [{
            "page": 1, "items": [], "tables": [table],
            "layout_provider": "PP-StructureV3",
        }])
        self.assertEqual(result["fields"]["BL_NUMBER"], "PSN0116980")
        self.assertEqual(result["fields"]["BL_NET_WEIGHT"], "100,000 KGS")
        self.assertEqual(result["fields"]["WEIGHT_UNIT"], "KGS")
        self.assertEqual(result["fields"]["PACK_NUMBER"], "550")
        self.assertEqual(result["fields"]["port_of_loading"], "PORT SUDAN")
        self.assertNotIn("bl_number", result["fields"])

    def test_certificate_number_uses_nearby_document_context_only(self):
        analysis = pdf_analysis.analyze_shipping_document_text(
            "PLANT QUARANTINE CERTIFICATE\nMINISTRY OF AGRICULTURE\n"
            "NO: 0123456/PQ\nFUMIGATION CERTIFICATE"
        )
        self.assertEqual(analysis["category"], "phytosanitary_certificate")
        self.assertEqual(analysis["fields"]["certificate_number"], "0123456/PQ")
        unrelated = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nNO: 0123456/PQ"
        )
        self.assertNotIn("certificate_number", unrelated["fields"])

    def test_weight_unit_is_inferred_from_weight_context_only_when_unique(self):
        result = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nNET WEIGHT 100,000 KGS\nGROSS WEIGHT 105000 KGS"
        )
        self.assertEqual(result["fields"]["WEIGHT_UNIT"], "KGS")
        ambiguous = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nNET WEIGHT 100 MT\nGROSS WEIGHT 105000 KGS"
        )
        self.assertNotIn("WEIGHT_UNIT", ambiguous["fields"])

    def test_outbound_progress_uses_waybill_receipts_and_transfer_weights(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 10, 1000, 'CIF', '{}', '{}')"""
            )
        def progress():
            return json.loads(self.request("/api/orders/1").read())["progress"]

        self.assertEqual(progress()["outbound_percent"], 0)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.executemany(
                "INSERT INTO waybills (BL_NUMBER, order_id, WAREHOUSE_RECEIPT_JSON) VALUES (?, 1, ?)",
                [
                    ("A", json.dumps({"total_net_weight": "1", "weight_unit": "T"})),
                    ("B", json.dumps({"total_net_weight": "2,000", "weight_unit": "KILOGRAMS"})),
                    ("C", json.dumps({"total_net_weight": "bad", "weight_unit": "KG"})),
                ],
            )
            connection.executemany(
                """INSERT INTO goods_transfers
                   (document_id, order_id, user_id, sale_id, BL_NUMBER, net_weight_kg)
                   VALUES (?, 1, ?, 1, 'A', ?)""",
                [(1, 1, "500"), (2, 1, "1000"), (3, 1, "bad"), (4, 2, "9000")],
            )
        result = progress()
        self.assertEqual(result["outbound_percent"], 50)
        self.assertEqual(result["invalid_outbound_receipts"], 1)
        self.assertEqual(result["invalid_outbound_transfers"], 1)
        self.assertEqual(
            json.loads(self.request("/api/orders").read())["orders"][0]["progress"]["outbound_percent"], 50
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE waybills SET WAREHOUSE_RECEIPT_JSON = NULL WHERE order_id = 1")
        self.assertEqual(progress()["outbound_percent"], 0)

    def test_order_progress_counts_distinct_documents_and_converts_weights(self):
        self.assertEqual(self.request("/api/orders/1").code, 401)
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'manual', 2, 1000, 'CIF', '{}', '{}')"""
            )
        def progress():
            return json.loads(self.request("/api/orders/1").read())["progress"]

        self.assertEqual(progress()["documents_percent"], 0)
        self.assertEqual(progress()["shipment_percent"], 0)
        self.assertEqual(progress()["warehouse_percent"], 0)
        self.assertEqual(progress()["sales_percent"], 0)

        def warehouse(weight, unit):
            return db_manager.create_order_related_document(
                1, 1, "warehouse.xlsx", "application/vnd.ms-excel", b"excel",
                {"category": "warehouse_manifest", "warehouse_receipt": {
                    "total_net_weight": weight, "weight_unit": unit,
                }},
            )["id"]

        first_manifest = warehouse("1,000", "KG")
        warehouse("0.5", "MT")
        invalid_manifest = warehouse("10", "unknown")
        result = progress()
        self.assertEqual(result["warehouse_percent"], 75)
        self.assertEqual(result["invalid_warehouse_weights"], 1)
        listed = json.loads(self.request("/api/orders").read())["orders"]
        self.assertEqual(listed[0]["progress"], result)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, first_manifest), 1)
        self.assertEqual(progress()["warehouse_percent"], 25)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, invalid_manifest), 1)
        self.assertEqual(progress()["invalid_warehouse_weights"], 0)

        def analyze(text):
            doc = db_manager.create_order_related_document(1, 1, "doc.pdf", "application/pdf", b"pdf")
            analysis = pdf_analysis.analyze_shipping_document_text(text)
            db_manager.update_order_related_analysis(doc["id"], 1, 1, analysis)
            return doc["id"]

        analyze("BILL OF LADING\nB/L No: BL-100\nNet Weight: 1,000 KGS")
        analyze("BILL OF LADING\nB/L No: BL-200\nNet Weight: 2 MT")
        analyze("CERTIFICATE OF ORIGIN\nB/L No: BL-100")
        analyze("CERTIFICATE OF ORIGIN\nB/L No: BL-100")
        fumigation = analyze("FUMIGATION CERTIFICATE\nB/L No: BL-100")
        first_waybill = next(
            item for item in db_manager.list_waybills(1, 1) if item["BL_NUMBER"] == "BL-100"
        )
        self.assertIn(fumigation, first_waybill["related_document_ids"])
        db_manager.create_order_related_document(
            1, 1, "old.pdf", "application/pdf", b"pdf",
            {"category": None, "text": "CERTIFICATE OF FUMIGATION\nB/L No: BL-200"},
        )
        analyze("FUMIGATION CERTIFICATE\nNo bill number")
        self.assertAlmostEqual(progress()["documents_percent"], 300 / 6)
        plant = analyze("PHYTOSANITARY CERTIFICATE\nB/L No: BL-100")
        analyze("CERTIFICATE OF ORIGIN\nB/L No: BL-200")
        analyze("PHYTOSANITARY CERTIFICATE\nB/L No: BL-200")
        self.assertEqual(progress()["documents_percent"], 100)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            sales = [
                ("1", "MT", "MT"), ("1000", "KG", "KG"),
                ("100", None, "LB"), ("1", "UNKNOWN", "KG"),
            ]
            for quantity, quantity_unit, price_unit in sales:
                connection.execute(
                    """INSERT INTO sales
                       (order_id, user_id, buyer_id, seller_name, seller_address,
                        buyer_name, buyer_address, currency, price_unit, unit_price,
                        quantity, quantity_unit, delivery_date)
                       VALUES (1, 1, 1, 'seller', 'address', 'buyer', 'address',
                               'USD', ?, '1', ?, ?, '2026-12-10')""",
                    (price_unit, quantity, quantity_unit),
                )
        result = progress()
        self.assertAlmostEqual(result["shipment_percent"], 150)
        self.assertEqual(result["documents_percent"], 100)
        self.assertAlmostEqual(result["sales_percent"], 102.26796185)
        self.assertEqual(result["uncounted_documents"], 0)
        self.assertEqual(result["invalid_sales"], 1)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE waybills SET WEIGHT_UNIT = 'unknown' WHERE BL_NUMBER = 'BL-200'")
        result = progress()
        self.assertEqual(result["missing_waybill_weights"], 1)
        self.assertAlmostEqual(result["shipment_percent"], 50)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, fumigation), 1)
        self.assertEqual(progress()["documents_percent"], 100)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, plant), 1)
        self.assertAlmostEqual(progress()["documents_percent"], 500 / 6)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE orders SET quantity_tons = 0 WHERE id = 1")
        self.assertIsNone(progress()["shipment_percent"])
        self.assertIsNone(progress()["warehouse_percent"])
        self.assertIsNone(progress()["sales_percent"])
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        headers = {"Content-Type": "application/json"}
        self.assertEqual(self.request("/api/auth", "POST", json.dumps({
            "mode": "register", "username": "progress_other", "password": "SecretPass123",
            "confirm_password": "SecretPass123",
        }).encode(), headers).code, 201)
        self.assertEqual(self.request("/api/orders/1").code, 404)

    def test_phytosanitary_upload_links_only_its_number_to_matching_waybill(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        for number in ("BL-123", "BL-OTHER"):
            document = db_manager.create_order_related_document(
                1, 1, f"{number}.pdf", "application/pdf", b"pdf"
            )
            db_manager.update_order_related_analysis(document["id"], 1, 1, {
                "category": "bill_of_lading",
                "fields": {
                    "BL_NUMBER": number, "BL_NET_WEIGHT": "100",
                    "GROSS_WEIGHT": "110", "WEIGHT_UNIT": "KGS",
                    "COO_INOVICE_NUMBER": "INV-ORIGINAL",
                },
            })

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        text = (
            "PHYTOSANITARY CERTIFICATE\nCertificate No: BLACK-999\n"
            "B/L No: BL-123\nNet Weight: 999 KGS\nInvoice No: INV-WRONG"
        )
        boundary = "plant-boundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="plant.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
            f"pdf\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="plant.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
            f"image\r\n--{boundary}--\r\n"
        ).encode()
        with patch.object(api_server.threading, "Thread", ImmediateThread), patch.object(
            pdf_analysis, "extract_pdf_text", return_value=(1, text)
        ), patch.object(image_analysis, "extract_document_ocr_text", return_value=text), patch.object(
            image_analysis, "extract_phytosanitary_document", return_value={
                "lines": ["PHY-456"], "phyto_parser": {
                    "template": "sudan_phyto_v1", "fields": {"bl_no": "BL-123"},
                },
            }
        ):
            response = self.request(
                "/api/orders/1/documents/related_documents", "POST", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(response.code, 201)
        uploaded_ids = {document["id"] for document in json.loads(response.read())["documents"]}
        result = json.loads(self.request("/api/orders/1/documents").read())
        waybills = {waybill["BL_NUMBER"]: waybill for waybill in result["waybills"]}
        self.assertEqual(waybills["BL-123"]["PHYTOSANITARY_NUMBER"], "PHY-456")
        self.assertEqual(waybills["BL-123"]["BL_NET_WEIGHT"], "100")
        self.assertEqual(waybills["BL-123"]["COO_INOVICE_NUMBER"], "INV-ORIGINAL")
        self.assertTrue(uploaded_ids.issubset(waybills["BL-123"]["related_document_ids"]))
        self.assertFalse(waybills["BL-OTHER"]["PHYTOSANITARY_NUMBER"])

    def test_order_upload_requires_explicit_waybill_binding_without_local_match(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.executemany(
                """INSERT INTO orders (user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (?, '', 1, 1, '', '{}', '{}')""", [(1,), (1,), (2,)]
            )
            connection.executemany("INSERT INTO waybills (BL_NUMBER, order_id) VALUES (?, ?)",
                                   [("OTHER", 2), ("PRIVATE", 3)])

        def upload(category, fields):
            doc = db_manager.create_order_related_document(1, 1, "file.pdf", "application/pdf", b"pdf")
            db_manager.update_order_related_analysis(doc["id"], 1, 1, {"category": category, "fields": fields})
            return doc["id"]

        def bind(doc_id, mode, number, order=1):
            return self.request(
                f"/api/orders/{order}/related-documents/{doc_id}/waybill", "PATCH",
                json.dumps({"mode": mode, "BL_NUMBER": number}).encode(),
                {"Content-Type": "application/json"},
            )

        origin = upload("certificate_of_origin", {"BL_NUMBER": "OTHER", "certificate_number": "C-123"})
        plant = upload("phytosanitary_certificate", {"certificate_number": "PHY-123"})
        invoice = upload("commercial_invoice", {"BL_NUMBER": "WRONG"})
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["waybills"], [])
        self.assertEqual([d["binding_status"] for d in details["related_documents"]], ["pending"] * 3)
        self.assertEqual(bind(origin, "existing", "OTHER", 2).code, 404)
        for number in ("OTHER", "PRIVATE"):
            self.assertEqual(bind(origin, "existing", number).code, 409)
            self.assertEqual(bind(origin, "create", number).code, 409)
        self.assertEqual(bind(plant, "create", " ").code, 400)
        self.assertEqual(bind(origin, "existing", "NEW").code, 409)
        self.assertEqual(db_manager.list_waybills(1, 1), [])
        self.assertEqual(bind(plant, "create", " BL/42 ").code, 200)
        self.assertEqual(bind(origin, "create", "BL/42").code, 409)
        self.assertEqual(bind(origin, "existing", "BL/42").code, 200)
        self.assertEqual(bind(invoice, "existing", "BL/42").code, 200)
        self.assertEqual(bind(origin, "create", "DUPLICATE").code, 409)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(len(details["waybills"]), 1)
        waybill = details["waybills"][0]
        self.assertEqual((waybill["COO_NUMBER"], waybill["PHYTOSANITARY_NUMBER"]), ("C-123", "PHY-123"))
        for doc in details["related_documents"]:
            self.assertEqual((doc["binding_status"], doc["bound_waybill"]), ("bound", "BL/42"))
            self.assertNotIn("waybill_error", doc["analysis"])

    def test_phytosanitary_document_before_bill_and_missing_fields(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )

        def save(text):
            document = db_manager.create_order_related_document(
                1, 1, "document.png", "image/png", b"image"
            )
            result = pdf_analysis.analyze_shipping_document_text(text)
            db_manager.update_order_related_analysis(document["id"], 1, 1, result)
            return result

        missing = save("PHYTOSANITARY CERTIFICATE\nCertificate No: PHY-999")
        self.assertEqual(missing["waybill_error"], "missing_bl_number")
        self.assertEqual(db_manager.list_waybills(1, 1), [])
        save("PHYTOSANITARY CERTIFICATE\nCertificate No: PHY-456\nB/L No: BL-123")
        self.assertEqual(db_manager.list_waybills(1, 1), [])
        pending = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(pending["binding_status"], "pending")
        save("BILL OF LADING\nB/L No: BL-123\nNet Weight: 100 KGS")
        db_manager.bind_order_document(1, 1, pending["id"], "existing", "BL-123")
        save("PHYTOSANITARY CERTIFICATE\nB/L No: BL-123")
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual(waybill["PHYTOSANITARY_NUMBER"], "PHY-456")
        self.assertEqual(waybill["BL_NET_WEIGHT"], "100")

    def test_coo_cleanup_and_manual_waybill_file_deletion(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
            connection.execute("INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('EXISTING', 1)")

        def certificate(number):
            doc = db_manager.create_order_related_document(1, 1, "coo.pdf", "application/pdf", b"pdf")
            db_manager.update_order_related_analysis(doc["id"], 1, 1, {
                "category": "certificate_of_origin", "fields": {"BL_NUMBER": number},
            })
            if number != "EXISTING":
                db_manager.bind_order_document(1, 1, doc["id"], "create", number)
            return doc["id"]

        for number in ("NEW", "EXISTING"):
            doc_id = certificate(number)
            self.assertEqual(self.request(f"/api/orders/1/related-documents/{doc_id}", "DELETE").code, 200)
        self.assertEqual([w["BL_NUMBER"] for w in db_manager.list_waybills(1)], ["EXISTING"])
        self.assertEqual(self.request("/api/orders/1/waybills/EXISTING", "DELETE").code, 200)
        keep = certificate("KEEP")
        certificate("BL/42")
        db_manager.create_waybill_generated_documents(
            1, 1, "BL/42", [("invoice.pdf", b"pdf"), ("packing.pdf", b"pdf")], "commercial_invoice"
        )
        path = "/api/orders/1/waybills/BL%2F42"
        self.assertEqual(self.request(path, "DELETE").code, 200)
        self.assertEqual(self.request(path, "DELETE").code, 404)
        self.assertEqual([doc["id"] for doc in db_manager.list_order_related_documents(1, 1)], [keep])
        self.assertEqual([w["BL_NUMBER"] for w in db_manager.list_waybills(1)], ["KEEP"])

    def test_waybill_documents_merge_and_preserve_order_ownership(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            for user_id in (1, 2):
                connection.execute(
                    """INSERT INTO orders
                       (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                        supplier_quote_basis, pricing_inputs, pricing_result, product, origin)
                       VALUES (?, '', 1, 1, '', '{}', '{}', 'cotton', 'Sudan')""",
                    (user_id,),
                )
        def analyze(user_id, order_id, text):
            document = db_manager.create_order_related_document(
                user_id, order_id, "document.pdf", "application/pdf", b"pdf"
            )
            result = pdf_analysis.analyze_shipping_document_text(text)
            db_manager.update_order_related_analysis(document["id"], user_id, order_id, result)
            return document["id"], result

        origin_id, origin = analyze(1, 1, (
            "CERTIFICATE OF ORIGIN\nCertificate No: COO-123\n"
            "Bill of Lading No: BL-123\nInvoice No: INV-123\nCountry of Origin: Sudan"
        ))
        self.assertEqual(origin["category"], "certificate_of_origin")
        db_manager.bind_order_document(1, 1, origin_id, "create", "BL-123")
        bill_id, _ = analyze(1, 1, (
            "BILL OF LADING\nB/L No: BL-123\nNet Weight: 100 KGS\nVessel: COTTON STAR"
        ))
        plant_id, plant = analyze(1, 1, (
            "PHYTOSANITARY CERTIFICATE\nCertificate No: PHY-456\nB/L No: BL-123"
        ))
        self.assertEqual(plant["category"], "phytosanitary_certificate")
        second_id, _ = analyze(1, 1, "BILL OF LADING\nB/L No: BL-999")
        waybills = {w["BL_NUMBER"]: w for w in db_manager.list_waybills(1, 1)}
        self.assertEqual(set(waybills), {"BL-123", "BL-999"})
        first = waybills["BL-123"]
        self.assertEqual(first["COO_NUMBER"], "COO-123")
        self.assertEqual(first["PHYTOSANITARY_NUMBER"], "PHY-456")
        self.assertEqual(first["BL_NET_WEIGHT"], "100")
        self.assertEqual(first["COO_INOVICE_NUMBER"], "INV-123")
        self.assertEqual(first["COUNTRY_OF_ORIGIN"], "Sudan")
        self.assertEqual(first["VESSEL"], "COTTON STAR")
        self.assertEqual(set(first["related_document_ids"]), {origin_id, bill_id, plant_id})
        _, missing = analyze(1, 1, "CERTIFICATE OF ORIGIN\nCertificate No: COO-UNKNOWN")
        self.assertEqual(missing["waybill_error"], "missing_bl_number")
        _, conflict = analyze(2, 2, "BILL OF LADING\nB/L No: BL-123")
        self.assertEqual(conflict["waybill_error"], "bl_number_conflict")
        self.assertEqual(db_manager.list_waybills(2), [])
        self.assertIsNone(db_manager.update_waybill(2, 1, "BL-123", {"BL_NUMBER": "STOLEN"}))
        with self.assertRaises(ValueError):
            db_manager.update_waybill(1, 1, "BL-123", {"BL_NUMBER": "BL-999"})
        self.assertEqual(db_manager.delete_order_related_document(2, 1, origin_id), 0)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, origin_id), 1)
        updated = db_manager.update_waybill(1, 1, "BL-123", {"BL_NUMBER": "BL-NEW"})
        self.assertEqual(set(updated["related_document_ids"]), {bill_id, plant_id})
        self.assertEqual(updated["COO_NUMBER"], "COO-123")
        db_manager.delete_order_related_document(1, 1, second_id)
        self.assertEqual(db_manager.update_waybill(1, 1, "BL-999", {"VOYAGE_NUMBER": "V1"})["VOYAGE_NUMBER"], "V1")
        db_manager.delete_order(1, 1)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM waybill_documents").fetchone()[0], 0)

    def test_excel_warehouse_manifest_is_analyzed_and_bound_to_waybill(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
            connection.execute(
                """INSERT INTO waybills
                   (BL_NUMBER, order_id, BL_NET_WEIGHT, GROSS_WEIGHT, WEIGHT_UNIT, PACK_NUMBER, PACK_UNIT)
                   VALUES ('BL-WEIGH-1', 1, '49', '51', 'MT', '2400', 'BALES')"""
            )
        workbook = Workbook()
        sheet = workbook.active
        for row in (
            ("提单号", "BL-WEIGH-1"),
            ("集装箱号", "毛重(KG)", "皮重(KG)", "净重(KG)", "包数",
             "溢/短包数", "净重盈亏(KG)"),
            ("TEMU0000001", 20010, 10, 20000, 1000, 1, 20),
            ("TEMU0000002", 30020, 20, 30000, 1500, -1, -30),
            ("合计", 50030, 30, 50000, 2500, 0, -10),
        ):
            sheet.append(row)
        content = io.BytesIO()
        workbook.save(content)
        workbook.close()

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)

        boundary = "warehouse-manifest-boundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; '
            'filename="warehouse.xlsx"\r\n'
            "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
        ).encode() + content.getvalue() + (
            f"\r\n--{boundary}--\r\n"
        ).encode()
        with patch.object(api_server.threading, "Thread", ImmediateThread), patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "warehouse_manifest"},
        ):
            response = self.request(
                "/api/orders/1/documents/related_documents",
                "POST",
                body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )

        self.assertEqual(response.code, 201)
        document = json.loads(response.read())["documents"][0]
        stored = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(stored["id"], document["id"])
        self.assertEqual(stored["category"], "warehouse_manifest")
        self.assertEqual(stored["analysis"]["waybill"], {"BL_NUMBER": "BL-WEIGH-1"})
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual(waybill["BL_NUMBER"], "BL-WEIGH-1")
        self.assertEqual(
            (waybill["BL_NET_WEIGHT"], waybill["GROSS_WEIGHT"], waybill["WEIGHT_UNIT"],
             waybill["PACK_NUMBER"], waybill["PACK_UNIT"]),
            ("49", "51", "MT", "2400", "BALES"),
        )
        self.assertEqual(
            (waybill["warehouse_receipt"]["total_net_weight"],
             waybill["warehouse_receipt"]["total_gross_weight"],
             waybill["warehouse_receipt"]["weight_unit"],
             waybill["warehouse_receipt"]["total_package_count"]),
            ("50000", "50030", "KG", "2500"),
        )
        with patch("business_managers.contract_maker.purchase_contract.build_contract_context", return_value={"product": "Cotton"}):
            packing = import_packinglist.build_packinglist_context({}, waybill, "user", {})
        self.assertEqual(
            (packing["total_net_weight"], packing["total_gross_weight"], packing["pack_number"]),
            ("49000", "51000", "2400"),
        )
        self.assertEqual(waybill["warehouse_receipt"]["package_variance"], "0")
        self.assertEqual(waybill["warehouse_receipt"]["net_weight_variance"], "-10")
        self.assertEqual(
            [container["container_number"] for container in waybill["warehouse_receipt"]["containers"]],
            ["TEMU0000001", "TEMU0000002"],
        )
        response = self.request("/api/orders/1/documents")
        self.assertEqual(response.code, 200)
        self.assertEqual(
            json.loads(response.read())["waybills"][0]["warehouse_receipt"],
            waybill["warehouse_receipt"],
        )
        self.assertEqual(json.loads(self.request("/api/orders/1").read())["progress"]["warehouse_percent"], 5000)
        with patch.object(api_server.threading, "Thread", ImmediateThread), patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "warehouse_manifest"},
        ):
            second = self.request(
                "/api/orders/1/documents/related_documents", "POST", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(second.code, 201)
        self.assertEqual(len(db_manager.list_waybills(1, 1)), 1)
        self.assertEqual(json.loads(self.request("/api/orders/1").read())["progress"]["warehouse_percent"], 10000)
        self.assertEqual(db_manager.delete_order_related_document(1, 1, document["id"]), 1)
        self.assertEqual(json.loads(self.request("/api/orders/1").read())["progress"]["warehouse_percent"], 5000)

    def test_manifest_remains_reviewable_when_qwen_is_unavailable(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute(
                "INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('BL-7227', 1)"
            )
        workbook = Workbook()
        sheet = workbook.active
        for row in (
            ("提单号", "BL-7227"),
            ("集装箱号", "毛重(KG)", "皮重(KG)", "净重(KG)", "包数"),
            ("TEMU0000001", 20010, 10, 20000, 1000),
        ):
            sheet.append(row)
        content = io.BytesIO()
        workbook.save(content)
        workbook.close()
        document = db_manager.create_order_related_document(
            1, 1, "manifest.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content.getvalue(),
        )
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            side_effect=ResponseError("unavailable", status_code=502),
        ):
            api_server.analyze_related_document(1, 1, document["id"], "zh-CN")

        stored = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(stored["analysis_status"], "complete")
        self.assertEqual(stored["category"], "warehouse_manifest")
        self.assertEqual(stored["binding_status"], "pending")
        self.assertEqual(stored["analysis"]["validation"]["qwen_status"], "failed")
        self.assertIsNone(stored["analysis"]["qwen"])
        self.assertIsNone(db_manager.list_waybills(1, 1)[0]["warehouse_receipt"])
        self.assertEqual(stored["analysis"]["warehouse_receipt"]["total_net_weight"], "20000")
        path = f"/api/orders/1/related-documents/{document['id']}"
        headers = {"Content-Type": "application/json"}
        response = self.request(
            f"{path}/waybill", "PATCH",
            json.dumps({"mode": "existing", "BL_NUMBER": "BL-7227"}).encode(),
            headers,
        )
        self.assertEqual(response.code, 200)
        self.assertEqual(
            db_manager.list_waybills(1, 1)[0]["warehouse_receipt"]["total_net_weight"], "20000"
        )
        response = self.request(
            path, "PATCH", json.dumps({"summary": "reviewed"}).encode(), headers
        )
        self.assertEqual(response.code, 200)
        self.assertEqual(
            db_manager.list_waybills(1, 1)[0]["warehouse_receipt"]["total_net_weight"], "20000"
        )

    def test_manifest_before_bill_and_legacy_analysis_keep_waybill_weights_separate(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        receipt = {
            "weight_unit": "KG", "total_net_weight": "50000",
            "total_gross_weight": "50030", "total_package_count": "2500",
        }
        legacy = {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-FIRST"},
            "waybill": {
                "BL_NUMBER": "BL-FIRST", "BL_NET_WEIGHT": "50000", "GROSS_WEIGHT": "50030",
                "WEIGHT_UNIT": "KG", "PACK_NUMBER": "2500", "PACK_UNIT": "BAGS",
            },
            "warehouse_receipt": receipt,
        }
        manifest = db_manager.create_order_related_document(1, 1, "manifest.xlsx", "application/vnd.ms-excel", b"x")
        db_manager.update_order_related_analysis(manifest["id"], 1, 1, legacy)
        self.assertEqual(db_manager.list_waybills(1, 1), [])
        db_manager.bind_order_document(1, 1, manifest["id"], "create", "BL-FIRST")
        waybill = db_manager.list_waybills(1, 1)[0]
        for field in ("BL_NET_WEIGHT", "GROSS_WEIGHT", "WEIGHT_UNIT", "PACK_NUMBER", "PACK_UNIT"):
            self.assertFalse(waybill[field])
        self.assertEqual(waybill["warehouse_receipt"], receipt)

        bill = db_manager.create_order_related_document(1, 1, "bill.pdf", "application/pdf", b"x")
        db_manager.update_order_related_analysis(bill["id"], 1, 1, {
            "category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-FIRST"},
            "waybill": {
                "BL_NUMBER": "BL-FIRST", "BL_NET_WEIGHT": "49", "GROSS_WEIGHT": "51",
                "WEIGHT_UNIT": "MT", "PACK_NUMBER": "2400", "PACK_UNIT": "BALES",
            },
        })
        db_manager.update_order_related_analysis(manifest["id"], 1, 1, legacy)
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual(
            (waybill["BL_NET_WEIGHT"], waybill["GROSS_WEIGHT"], waybill["WEIGHT_UNIT"],
             waybill["PACK_NUMBER"], waybill["PACK_UNIT"]),
            ("49", "51", "MT", "2400", "BALES"),
        )
        self.assertEqual(waybill["warehouse_receipt"], receipt)

    def test_sale_invoice_saves_selected_weights_and_prevents_duplicate_containers(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        self.assertEqual(self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }), headers).code, 200)
        response = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer", "company_address": "Address",
            "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(response.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, product, source_quotation_product, benchmark_source,
                   quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 2, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute(
                "INSERT INTO waybills (BL_NUMBER, order_id, BL_NET_WEIGHT, WEIGHT_UNIT) VALUES ('BL-1', 1, '1000', 'KG')"
            )
        receipt = {
            "weight_unit": "KG", "total_net_weight": "600", "total_gross_weight": "625",
            "total_package_count": "25",
            "containers": [
                {"container_number": "AAA1", "gross_weight": "312", "net_weight": "300", "package_count": "12"},
                {"container_number": "BBB2", "gross_weight": "208", "net_weight": "200", "package_count": "8"},
                {"container_number": "CCC3", "gross_weight": "105", "net_weight": "100", "package_count": "5"},
            ],
        }
        doc = db_manager.create_order_related_document(1, 1, "manifest.xlsx", "application/vnd.ms-excel", b"x")
        db_manager.update_order_related_analysis(doc["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-1"},
            "waybill": {"BL_NUMBER": "BL-1", "BL_NET_WEIGHT": "1000", "WEIGHT_UNIT": "KG"},
            "warehouse_receipt": receipt,
        })
        sale = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "CNY",
            "price_unit": "KG", "unit_price": "2", "quantity": "800", "quantity_unit": "KG",
            "delivery_date": "2027-01-10",
            "waybills": [{"bl_number": "BL-1", "quantity": "800", "quantity_unit": "KG"}],
        }
        response = self.request("/api/orders/1/sales", "POST", body(sale), headers)
        self.assertEqual(response.code, 201)
        sale_id = json.loads(response.read())["sale"]["id"]
        second_sale = {**sale, "quantity": "200", "waybills": [
            {"bl_number": "BL-1", "quantity": "200", "quantity_unit": "KG"}]}
        response = self.request("/api/orders/1/sales", "POST", body(second_sale), headers)
        self.assertEqual(response.code, 201)
        other_sale_id = json.loads(response.read())["sale"]["id"]
        path = "/api/orders/1/waybills/BL-1/sale-invoices"
        request = {"sale_id": str(sale_id), "containers": [{"container_number": "AAA1"}]}
        with patch.object(sale_invoice, "TEMPLATE_DIR", Path(self.temp_dir.name)):
            self.assertEqual(self.request(path, "POST", body(request), headers).code, 500)
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["invoiced_containers"], [])
        self.assertEqual(self.request(path, "POST", body(request), headers).code, 201)
        self.assertEqual(self.request("/api/orders/1/waybills/BL-1", "DELETE").code, 409)
        self.assertEqual(self.request(path, "POST", body(request), headers).code, 400)
        self.assertEqual(self.request(path, "POST", body({
            **request, "sale_id": str(other_sale_id),
        }), headers).code, 400)
        self.assertEqual(self.request(path, "POST", body({
            **request, "containers": [{"container_number": "BBB2"}],
        }), headers).code, 201)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(set(details["waybills"][0]["invoiced_containers"]), {"AAA1", "BBB2"})
        self.assertEqual(details["waybills"][0]["outbound_containers"], [])
        first, second = sorted(details["sale_invoices"], key=lambda item: item["id"])
        self.assertTrue(first["invoice_no"].endswith("-001"))
        self.assertTrue(second["invoice_no"].endswith("-002"))
        self.assertEqual((first["payable_weight_kg"], first["payable_amount"], first["currency"]),
                         ("300", "600.01", "CNY"))
        pdf = self.request(f"/api/orders/1/sale-invoices/{first['id']}/invoice")
        self.assertEqual(pdf.headers.get_content_type(), "application/pdf")
        text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf.read())).pages)
        for expected in ("480", "960.02", "300", "600.01", first["invoice_no"]):
            self.assertIn(expected, text)
        pdf = self.request(f"/api/orders/1/sale-invoices/{first['id']}/packing-list")
        text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf.read())).pages)
        self.assertIn("AAA1", text)
        self.assertIn("480", text)
        self.assertNotIn("BBB2", text)
        with self.assertRaises(sale_invoice.SaleInvoiceError):
            sale_invoice.create_invoice(2, 1, "BL-1", request)
        self.assertIsNone(db_manager.get_sale_invoice_file(2, 1, first["id"], "invoice"))
        self.assertEqual(self.request("/api/orders/1/waybills/BL-1/goods-transfers", "POST", body({
            "sale_id": str(other_sale_id), "container_number": "AAA1",
            "custodian": "Warehouse", "date": "2026-12-06",
        }), headers).code, 201)
        changed_doc = db_manager.create_order_related_document(1, 1, "new.xlsx", "application/vnd.ms-excel", b"x")
        db_manager.update_order_related_analysis(changed_doc["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-1"},
            "waybill": {"BL_NUMBER": "BL-1"},
            "warehouse_receipt": {**receipt, "total_net_weight": "601"},
        })
        changed = next(item for item in db_manager.list_order_related_documents(1, 1) if item["id"] == changed_doc["id"])
        self.assertEqual(changed["analysis"]["waybill_error"], "warehouse_invoice_locked")

        concurrent_request = {**request, "containers": [{"container_number": "CCC3"}]}
        def create_same_invoice():
            try:
                return sale_invoice.create_invoice(1, 1, "BL-1", concurrent_request)
            except sale_invoice.SaleInvoiceError:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: create_same_invoice(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        db_manager.update_waybill(1, 1, "BL-1", {"BL_NUMBER": "BL-NEW"})
        self.assertEqual(set(db_manager.list_waybills(1, 1)[0]["invoiced_containers"]), {"AAA1", "BBB2", "CCC3"})
        self.assertTrue(all(record["BL_NUMBER"] == "BL-NEW" for record in db_manager.list_sale_invoices(1, 1)))
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "DELETE").code, 200)
        self.assertEqual(self.request(f"/api/orders/1/sale-invoices/{first['id']}/invoice").code, 200)
        self.assertEqual(db_manager.delete_sale_invoice(2, 1, first["id"]), 0)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """CREATE TRIGGER block_invoice_delete BEFORE DELETE ON sale_invoices
                   BEGIN SELECT RAISE(ABORT, 'delete blocked'); END"""
            )
        delete_path = f"/api/orders/1/sale-invoices/{first['id']}"
        self.assertEqual(self.request(delete_path, "DELETE").code, 500)
        self.assertIn("AAA1", db_manager.list_waybills(1, 1)[0]["invoiced_containers"])
        self.assertEqual(self.request(f"{delete_path}/packing-list").code, 200)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("DROP TRIGGER block_invoice_delete")
        self.assertEqual(self.request(delete_path, "DELETE").code, 200)
        self.assertEqual(self.request(delete_path, "DELETE").code, 404)
        self.assertEqual(self.request(f"{delete_path}/invoice").code, 404)
        self.assertEqual(self.request(f"{delete_path}/packing-list").code, 404)
        self.assertNotIn("AAA1", db_manager.list_waybills(1, 1)[0]["invoiced_containers"])
        self.assertIn("AAA1", db_manager.list_waybills(1, 1)[0]["outbound_containers"])
        new_request = {**request, "sale_id": str(other_sale_id)}
        self.assertEqual(self.request("/api/orders/1/waybills/BL-NEW/sale-invoices", "POST", body(new_request), headers).code, 201)
        self.assertTrue(db_manager.list_sale_invoices(1, 1)[0]["invoice_no"].endswith("-004"))

    def test_cotton_sale_invoice_reads_exchange_rate_from_stored_json(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value).encode()
        self.assertEqual(self.register().code, 201)
        self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_address": "Address",
            "foreign_bank_account": "", "cny_bank_account": "",
        }), headers)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "Buyer",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, product, source_quotation_product, benchmark_source,
                    quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis,
                    pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 1, 1000, 'CIF',
                           '{"fx_cny_per_usd":"7.1"}', '{}')"""
            )
            connection.execute(
                "INSERT INTO waybills (BL_NUMBER, order_id, BL_NET_WEIGHT, WEIGHT_UNIT) "
                "VALUES ('BL-FX', 1, '1000', 'KG')"
            )
        sale = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "USD",
            "price_currency": "USC", "price_unit": "LB", "unit_price": "75",
            "fx_cny_per_usd": "7.1",
            "quantity": "1000", "quantity_unit": "KG",
            "delivery_date": "2027-01-10",
            "waybills": [{"bl_number": "BL-FX", "quantity": "1000", "quantity_unit": "KG"}],
        }
        created = self.request("/api/orders/1/sales", "POST", body(sale), headers)
        sale_id = json.loads(created.read())["sale"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE sales SET fx_cny_per_usd = NULL WHERE id = ?", (sale_id,))
        receipt = {
            "weight_unit": "KG", "total_net_weight": "1000",
            "total_gross_weight": "1020", "total_package_count": "20",
            "containers": [{
                "container_number": "FX1", "net_weight": "1000",
                "gross_weight": "1020", "package_count": "20",
            }],
        }
        document = db_manager.create_order_related_document(
            1, 1, "manifest.xlsx", "application/vnd.ms-excel", b"x"
        )
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-FX"},
            "waybill": {"BL_NUMBER": "BL-FX", "BL_NET_WEIGHT": "1000", "WEIGHT_UNIT": "KG"},
            "warehouse_receipt": receipt,
        })
        response = self.request("/api/orders/1/documents")
        container = json.loads(response.read())["waybills"][0]["warehouse_receipt"]["containers"][0]
        self.assertEqual(container["purchase_amount"], {"amount": "1000.00", "currency": "USD"})
        self.assertEqual(container["sales_amounts"][str(sale_id)], {
            "amount": "11739.62", "currency": "CNY",
        })
        response = self.request(
            "/api/orders/1/waybills/BL-FX/sale-invoices", "POST",
            body({"sale_id": str(sale_id), "containers": [{"container_number": "FX1"}]}),
            headers,
        )
        self.assertEqual(response.code, 201)
        invoice = db_manager.list_sale_invoices(1, 1)[0]
        self.assertEqual(invoice["currency"], "CNY")
        self.assertEqual(invoice["payable_amount"], "11739.62")

    def test_goods_transfer_product_placeholder_and_legacy_template(self):
        template = Path(self.temp_dir.name) / "transfer.xlsx"
        values = {
            "date": "2026-12-06", "storage_end": "2026-12-13",
            "custodian": "Warehouse", "buyer": "Buyer", "seller": "Seller",
            "bl_number": "BL-1", "full": True, "product": "芝麻",
            "rows": [{"number": "BL-1", "gross_weight": "520", "net_weight": "500", "packages": "20"}],
        }
        for product in ("棉花", "{product_chinese}"):
            workbook = load_workbook(goods_transfer.TEMPLATE)
            workbook["goods_transfer_notice"]["B8"] = f"项下以下{product}货权转至受让方名下。"
            workbook.save(template)
            workbook.close()
            with patch.object(goods_transfer, "TEMPLATE", template):
                pdf = goods_transfer._render_pdf(values)
            text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
            self.assertIn("芝麻", text)

    def test_transfer_approval_checks_receipts_and_locks_documents(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, product, source_quotation_product, benchmark_source,
                    quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis,
                    pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 1, 1000, 'CIF', '{}', '{}')"""
            )
            sale_id = connection.execute(
                """INSERT INTO sales
                   (order_id, user_id, buyer_id, seller_name, seller_address,
                    buyer_name, buyer_address, product, currency, price_unit,
                    unit_price, quantity, delivery_date)
                   VALUES (1, 1, 1, 'Seller', 'Address', 'Buyer', 'Address',
                           'Cotton', 'CNY', 'KG', '1', '200', '2027-01-10')"""
            ).lastrowid
            document_id = connection.execute(
                """INSERT INTO order_related_documents
                   (order_id, user_id, filename, content_type, size_bytes,
                    category, analysis_status, content)
                   VALUES (1, 1, 'transfer.pdf', 'application/pdf', 3,
                           'goods_transfer_notice', 'complete', X'706466')"""
            ).lastrowid
            transfer_id = connection.execute(
                """INSERT INTO goods_transfers
                   (document_id, order_id, user_id, sale_id, BL_NUMBER, net_weight_kg)
                   VALUES (?, 1, 1, ?, 'BL-1', '50')""",
                (document_id, sale_id),
            ).lastrowid
            invoice_id = connection.execute(
                """INSERT INTO sale_invoices
                   (order_id, user_id, sale_id, buyer_name, BL_NUMBER, invoice_no,
                    payable_weight_kg, payable_amount, currency, invoice_pdf, packing_pdf)
                   VALUES (1, 1, ?, 'Buyer', 'BL-1', 'LOCK-INVOICE',
                           '50', '50', 'CNY', X'00', X'00')""",
                (sale_id,),
            ).lastrowid
            connection.execute(
                """INSERT INTO sale_invoice_containers
                   (invoice_id, order_id, BL_NUMBER, container_number)
                   VALUES (?, 1, 'BL-1', 'BOX1')""",
                (invoice_id,),
            )
            connection.execute(
                """INSERT INTO goods_transfer_containers
                   (transfer_id, order_id, BL_NUMBER, container_number)
                   VALUES (?, 1, 'BL-1', 'BOX1')""",
                (transfer_id,),
            )
            upload_id = connection.execute(
                """INSERT INTO uploads
                   (user_id, filename, content_type, size_bytes, content)
                   VALUES (1, 'receipt.pdf', 'application/pdf', 3, X'706466')"""
            ).lastrowid
            connection.execute(
                """INSERT INTO receipts
                   (user_id, order_id, sale_id, receipt_date, source_upload_id,
                    source_filename, amount, currency, payer, payee)
                   VALUES (1, 1, ?, '2026-12-12', ?, 'receipt.pdf',
                           49.99, 'CNY', 'Buyer', 'Seller')""",
                (sale_id, upload_id),
            )
        with self.assertRaises(goods_transfer.TransferApprovalError):
            goods_transfer.approve_transfer(1, 1, transfer_id)
        self.assertEqual(
            sale_manager.list_sales(1)[0]["verified_delivered_weight_kg"], "0"
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE receipts SET amount = 50 WHERE sale_id = ?", (sale_id,))
        preview = goods_transfer.approve_transfer(1, 1, transfer_id)
        self.assertEqual(preview["current_amount"], "50.00")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE sales SET currency = 'USD', price_currency = 'USC', "
                "price_unit = 'LB', unit_price = '75', fx_cny_per_usd = '6.8' WHERE id = ?",
                (sale_id,),
            )
            connection.execute("UPDATE orders SET pricing_inputs = '{\"fx_cny_per_usd\":\"7.1\"}' WHERE id = 1")
            connection.execute("UPDATE receipts SET amount = 1000 WHERE sale_id = ?", (sale_id,))
        self.assertEqual(
            goods_transfer.approve_transfer(1, 1, transfer_id)["current_amount"], "562.18"
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "UPDATE sales SET currency = 'CNY', price_currency = NULL, price_unit = 'KG', "
                "unit_price = '1', fx_cny_per_usd = NULL WHERE id = ?", (sale_id,),
            )
            connection.execute("UPDATE receipts SET amount = 50 WHERE sale_id = ?", (sale_id,))
        goods_transfer.approve_transfer(1, 1, transfer_id, commit=True)
        self.assertEqual(
            sale_manager.list_sales(1)[0]["verified_delivered_weight_kg"], "50"
        )
        self.assertEqual(
            db_manager.delete_order_related_document(1, 1, document_id), 0
        )
        self.assertEqual(db_manager.delete_sale_invoice(1, 1, invoice_id), 0)

    def test_goods_transfer_tracks_delivery_and_rolls_back_on_delete(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value, ensure_ascii=False).encode()
        self.assertEqual(self.register().code, 201)
        profile = {
            "company_name": "Seller", "company_name_zh": "卖方公司",
            "company_address": "Address", "foreign_bank_account": "", "cny_bank_account": "",
        }
        self.assertEqual(self.request("/api/user-profile", "PATCH", body(profile), headers).code, 200)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "买方公司",
            "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, product, source_quotation_product, benchmark_source,
                   quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 1, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute(
                "INSERT INTO waybills (BL_NUMBER, order_id, BL_NET_WEIGHT, WEIGHT_UNIT) VALUES ('BL-1', 1, '500', 'KG')"
            )
        receipt = {
            "weight_unit": "KG", "total_net_weight": "500", "total_gross_weight": "520",
            "total_package_count": "20", "weighing_place": "青岛仓库",
            "containers": [
                {"container_number": "AAA1", "gross_weight": "312", "net_weight": "300", "package_count": "12"},
                {"container_number": "BBB2", "gross_weight": "208", "net_weight": "200", "package_count": "8"},
            ],
        }
        doc = db_manager.create_order_related_document(1, 1, "manifest.xlsx", "application/vnd.ms-excel", b"x")
        db_manager.update_order_related_analysis(doc["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-1"},
            "waybill": {"BL_NUMBER": "BL-1", "BL_NET_WEIGHT": "500", "WEIGHT_UNIT": "KG"},
            "warehouse_receipt": receipt,
        })
        def outbound():
            return json.loads(self.request("/api/orders/1").read())["progress"]["outbound_percent"]

        self.assertEqual(outbound(), 0)
        sale = {
            "buyer_id": buyer_id, "seller_id": "default", "currency": "CNY",
            "price_unit": "KG", "unit_price": "1", "quantity": "400", "quantity_unit": "KG",
            "delivery_date": "2027-01-10",
            "waybills": [{"bl_number": "BL-1", "quantity": "400", "quantity_unit": "KG"}],
        }
        response = self.request("/api/orders/1/sales", "POST", body(sale), headers)
        self.assertEqual(response.code, 201)
        sale_id = json.loads(response.read())["sale"]["id"]
        second_sale = {**sale, "quantity": "100", "waybills": [
            {"bl_number": "BL-1", "quantity": "100", "quantity_unit": "KG"}]}
        response = self.request("/api/orders/1/sales", "POST", body(second_sale), headers)
        self.assertEqual(response.code, 201)
        other_sale_id = json.loads(response.read())["sale"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            cursor = connection.execute(
                """INSERT INTO sale_invoices
                   (order_id, user_id, sale_id, buyer_name, BL_NUMBER, invoice_no,
                    payable_weight_kg, payable_amount, currency, invoice_pdf, packing_pdf)
                   VALUES (1, 1, ?, 'Buyer', 'BL-1', 'INV-TRANSFER', '500', '500',
                           'CNY', X'00', X'00')""",
                (sale_id,),
            )
            connection.executemany(
                """INSERT INTO sale_invoice_containers
                   (invoice_id, order_id, BL_NUMBER, container_number)
                   VALUES (?, 1, 'BL-1', ?)""",
                [(cursor.lastrowid, "AAA1"), (cursor.lastrowid, "BBB2")],
            )
        path = "/api/orders/1/waybills/BL-1/goods-transfers"
        request = {"sale_id": str(sale_id), "container_number": "", "custodian": "青岛仓库", "date": "2026-12-06"}
        with self.assertRaises(goods_transfer.TransferError):
            goods_transfer.create_transfer(2, 1, "BL-1", request)
        response = self.request(path, "POST", body(request), headers)
        self.assertEqual(response.code, 201)
        full_over_sale = json.loads(response.read())["document_id"]
        self.assertEqual(self.request("/api/orders/1/waybills/BL-1", "DELETE").code, 409)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(next(item for item in details["sales"] if item["id"] == sale_id)["delivered_weight_kg"], "500")
        self.assertEqual(outbound(), 100)
        self.assertEqual(self.request(path, "POST", body(request), headers).code, 400)
        self.assertEqual(self.request(path, "POST", body({
            **request, "sale_id": str(other_sale_id), "container_number": "AAA1",
        }), headers).code, 400)
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "PATCH", body(sale), headers).code, 200)
        self.assertEqual(self.request(f"/api/orders/1/related-documents/{full_over_sale}", "DELETE").code, 200)
        self.assertEqual(outbound(), 0)
        self.assertEqual(self.request(f"/api/orders/1/sales/{other_sale_id}", "DELETE").code, 200)
        request["container_number"] = "AAA1"
        self.assertEqual(self.request(path, "POST", body({**request, "custodian": "仓" * 200}), headers).code, 400)
        with patch.object(goods_transfer, "TEMPLATE", Path(self.temp_dir.name) / "missing.xlsx"):
            self.assertEqual(self.request(path, "POST", body(request), headers).code, 500)
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["outbound_containers"], [])
        response = self.request(path, "POST", body(request), headers)
        self.assertEqual(response.code, 201)
        transfer_doc = json.loads(response.read())["document_id"]
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["waybills"][0]["outbound_containers"], ["AAA1"])
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "300")
        self.assertEqual(outbound(), 60)
        pdf = self.request(f"/api/orders/1/related-documents/{transfer_doc}/content")
        text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf.read())).pages)
        for expected in ("货物转让通知", "青岛仓库", "买方公司", "卖方公司", "AAA1", "2026-12-13"):
            self.assertIn(expected, text)
        other_doc = db_manager.create_order_related_document(1, 1, "new.xlsx", "application/vnd.ms-excel", b"x")
        updated_receipt = {**receipt, "total_net_weight": "501"}
        db_manager.update_order_related_analysis(other_doc["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-1"},
            "waybill": {"BL_NUMBER": "BL-1"}, "warehouse_receipt": updated_receipt,
        })
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["warehouse_receipt"], receipt)
        documents = db_manager.list_order_related_documents(1, 1)
        self.assertEqual(next(d for d in documents if d["id"] == other_doc["id"])["analysis"]["waybill_error"],
                         "warehouse_invoice_locked")
        self.assertEqual(outbound(), 60)
        self.assertEqual(self.request(path, "POST", body(request), headers).code, 400)
        self.assertEqual(self.request(path, "POST", body({**request, "container_number": ""}), headers).code, 400)
        reduced = {**sale, "quantity": "200", "waybills": [
            {"bl_number": "BL-1", "quantity": "200", "quantity_unit": "KG"}]}
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "PATCH", body(reduced), headers).code, 200)
        response = self.request(path, "POST", body({**request, "container_number": "BBB2"}), headers)
        self.assertEqual(response.code, 201)
        second_transfer = json.loads(response.read())["document_id"]
        self.assertEqual(self.request(path, "POST", body({**request, "container_number": "BBB2"}), headers).code, 400)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "500")
        self.assertEqual(outbound(), 100)
        self.assertEqual(self.request(f"/api/orders/1/related-documents/{second_transfer}", "DELETE").code, 200)
        self.assertEqual(self.request(
            f"/api/orders/1/related-documents/{transfer_doc}", "DELETE"
        ).code, 200)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["waybills"][0]["outbound_containers"], [])
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "0")
        self.assertEqual(outbound(), 0)
        sale["quantity"] = "500"
        sale["waybills"][0]["quantity"] = "500"
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "PATCH", body(sale), headers).code, 200)
        response = self.request(path, "POST", body({**request, "container_number": ""}), headers)
        self.assertEqual(response.code, 201)
        full_document = json.loads(response.read())["document_id"]
        pdf = self.request(f"/api/orders/1/related-documents/{full_document}/content")
        text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf.read())).pages)
        for expected in ("单号", "BL-1", "500", "520"):
            self.assertIn(expected, text)
        self.assertEqual(set(db_manager.list_waybills(1, 1)[0]["outbound_containers"]), {"AAA1", "BBB2"})
        self.assertEqual(self.request(f"/api/orders/1/related-documents/{full_document}", "DELETE").code, 200)

        def create_same_container():
            try:
                return goods_transfer.create_transfer(1, 1, "BL-1", request)
            except goods_transfer.TransferError:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: create_same_container(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        full_document = next(result for result in results if result is not None)
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "DELETE").code, 200)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["waybills"][0]["outbound_containers"], [])
        self.assertFalse(any(item["id"] == full_document for item in details["related_documents"]))

    def test_warehouse_weighing_place_variants(self):
        for row in (["计重地点", "青岛仓库"], ["计重地点：青岛仓库"]):
            with self.subTest(row=row):
                self.assertEqual(excel_analysis._find_weighing_place([("sheet", pd.DataFrame([row]))]), "青岛仓库")

    def test_goods_transfer_pdf_keeps_all_content_within_printable_margins(self):
        rows = [{"number": f"CONTAINER{i:07}", "gross_weight": "123456.78",
                 "net_weight": "123000.12", "packages": "1000"} for i in range(5)]
        values = {
            "date": "2026-12-06", "storage_end": "2026-12-13",
            "custodian": "青岛保税仓储有限公司", "buyer": "青岛受让方贸易有限公司",
            "seller": "青岛转让方贸易有限公司", "bl_number": "LONG-BILL-123456789",
            "product": "棉花", "full": False, "rows": rows,
        }
        margin = 15 * mm
        for selected in (rows[:1], rows):
            with self.subTest(containers=len(selected)):
                pdf = PdfReader(io.BytesIO(goods_transfer._render_pdf({**values, "rows": selected})))
                self.assertEqual(len(pdf.pages), 1 if len(selected) == 1 else 2)
                for page in pdf.pages:
                    self.assertAlmostEqual(float(page.mediabox.width), A4[0], places=3)
                    self.assertAlmostEqual(float(page.mediabox.height), A4[1], places=3)
                    segments = []
                    start = None

                    def check_text(text, cm, tm, font, size):
                        text = text.strip()
                        if not text:
                            return
                        x, y = tm[4], tm[5]
                        width = pdfmetrics.stringWidth(text, goods_transfer.DOCUMENT_FONT, size)
                        self.assertGreaterEqual(x, margin)
                        self.assertLessEqual(x + width, A4[0] - margin)
                        self.assertGreaterEqual(y - size * 0.25, margin)
                        self.assertLessEqual(y + size, A4[1] - margin)

                    def check_line(operator, operands, cm, tm):
                        nonlocal start
                        if operator in (b"m", b"l"):
                            x, y = map(float, operands)
                            self.assertGreaterEqual(x - 0.5, margin)
                            self.assertLessEqual(x + 0.5, A4[0] - margin)
                            self.assertGreaterEqual(y - 0.5, margin)
                            self.assertLessEqual(y + 0.5, A4[1] - margin)
                            if operator == b"m":
                                start = (x, y)
                            elif start is not None:
                                segments.append((*start, x, y))
                                start = (x, y)

                    page.extract_text(visitor_text=check_text, visitor_operand_before=check_line)
                    bottom = min(min(y1, y2) for _, y1, _, y2 in segments)
                    left = min(min(x1, x2) for x1, _, x2, _ in segments)
                    right = max(max(x1, x2) for x1, _, x2, _ in segments)
                    bottom_lines = sorted(
                        (min(x1, x2), max(x1, x2))
                        for x1, y1, x2, y2 in segments
                        if abs(y1 - bottom) < 0.01 and abs(y2 - bottom) < 0.01
                    )
                    self.assertTrue(bottom_lines, "Missing bottom border")
                    covered = left
                    for x1, x2 in bottom_lines:
                        self.assertLessEqual(x1, covered + 0.01, "Gap in bottom border")
                        covered = max(covered, x2)
                    self.assertGreaterEqual(covered + 0.01, right)
                    for edge in (left, right):
                        self.assertTrue(any(
                            abs(x1 - edge) < 0.01 and abs(x2 - edge) < 0.01
                            and abs(min(y1, y2) - bottom) < 0.01
                            for x1, y1, x2, y2 in segments
                        ), "Side border does not meet bottom border")
                text = "\n".join(page.extract_text() for page in pdf.pages)
                for row in selected:
                    self.assertIn(row["number"], text)
                self.assertIn(values["custodian"], text)
                self.assertIn(values["buyer"], text)
                self.assertIn(values["seller"], text)

    def test_selected_containers_create_one_paginated_notice_and_record(self):
        headers = {"Content-Type": "application/json"}
        body = lambda value: json.dumps(value, ensure_ascii=False).encode()
        self.assertEqual(self.register().code, 201)
        self.request("/api/user-profile", "PATCH", body({
            "company_name": "Seller", "company_name_zh": "卖方",
            "company_address": "Address", "foreign_bank_account": "", "cny_bank_account": "",
        }), headers)
        buyer = self.request("/api/suppliers", "POST", body({
            "short_name": "BUY", "company_name": "买方", "company_address": "Address", "bank_account": "",
        }), headers)
        buyer_id = str(json.loads(buyer.read())["supplier"]["id"])
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders (user_id, product, source_quotation_product, benchmark_source,
                   quantity_tons, supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, 'Cotton', 'cotton', 'manual', 1, 1000, 'CIF', '{}', '{}')"""
            )
            connection.execute(
                "INSERT INTO waybills (BL_NUMBER, order_id, BL_NET_WEIGHT, WEIGHT_UNIT) VALUES ('BL-1', 1, '615', 'KG')"
            )
        containers = [{"container_number": f"BOX{i}", "gross_weight": str(110 + i),
                       "net_weight": str(100 + i), "package_count": str(10 + i)} for i in range(6)]
        receipt = {"weight_unit": "KG", "total_net_weight": "615", "total_gross_weight": "675",
                   "total_package_count": "75", "containers": containers}
        doc = db_manager.create_order_related_document(1, 1, "manifest.xlsx", "application/vnd.ms-excel", b"x")
        db_manager.update_order_related_analysis(doc["id"], 1, 1, {
            "category": "warehouse_manifest", "fields": {"BL_NUMBER": "BL-1"},
            "waybill": {"BL_NUMBER": "BL-1", "BL_NET_WEIGHT": "615", "WEIGHT_UNIT": "KG"},
            "warehouse_receipt": receipt,
        })
        sale = {"buyer_id": buyer_id, "seller_id": "default", "currency": "CNY",
                "price_unit": "KG", "unit_price": "1", "quantity": "510", "quantity_unit": "KG",
                "delivery_date": "2027-01-10",
                "waybills": [{"bl_number": "BL-1", "quantity": "510", "quantity_unit": "KG"}]}
        sale_id = json.loads(self.request("/api/orders/1/sales", "POST", body(sale), headers).read())["sale"]["id"]
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            cursor = connection.execute(
                """INSERT INTO sale_invoices
                   (order_id, user_id, sale_id, buyer_name, BL_NUMBER, invoice_no,
                    payable_weight_kg, payable_amount, currency, invoice_pdf, packing_pdf)
                   VALUES (1, 1, ?, 'Buyer', 'BL-1', 'INV-MULTI', '615', '615',
                           'CNY', X'00', X'00')""",
                (sale_id,),
            )
            connection.executemany(
                """INSERT INTO sale_invoice_containers
                   (invoice_id, order_id, BL_NUMBER, container_number)
                   VALUES (?, 1, 'BL-1', ?)""",
                [(cursor.lastrowid, f"BOX{i}") for i in range(6)],
            )
        path = "/api/orders/1/waybills/BL-1/goods-transfers"
        request = {"sale_id": str(sale_id), "custodian": "青岛仓库", "date": "2026-12-06",
                   "containers": [{"container_number": f"BOX{i}"} for i in range(5)]}
        self.assertEqual(self.request(path, "POST", body({**request, "containers": []}), headers).code, 400)
        self.assertEqual(self.request(path, "POST", body({
            **request, "containers": request["containers"] + [request["containers"][0]]
        }), headers).code, 400)
        response = self.request(path, "POST", body(request), headers)
        self.assertEqual(response.code, 201)
        document_id = json.loads(response.read())["document_id"]
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(len(details["goods_transfers"]), 1)
        record = details["goods_transfers"][0]
        self.assertEqual(record["document_id"], document_id)
        self.assertEqual(record["containers"], [f"BOX{i}" for i in range(5)])
        self.assertEqual(record["net_weight_kg"], "510")
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "510")
        pdf = PdfReader(io.BytesIO(self.request(f"/api/orders/1/related-documents/{document_id}/content").read()))
        self.assertEqual(len(pdf.pages), 2)
        text = " ".join(page.extract_text() or "" for page in pdf.pages)
        for i in range(5):
            self.assertIn(f"BOX{i}\n{110 + i}\n{100 + i}\n{10 + i}", text)
        self.assertNotIn("BOX5", text)
        self.assertEqual(self.request(path, "POST", body(request), headers).code, 400)
        response = self.request(path, "POST", body({
            **request, "containers": [{"container_number": "BOX5"}]
        }), headers)
        self.assertEqual(response.code, 201)
        second_transfer = json.loads(response.read())["document_id"]
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "615")
        self.assertEqual(self.request(f"/api/orders/1/related-documents/{second_transfer}", "DELETE").code, 200)
        self.assertEqual(self.request(f"/api/orders/1/related-documents/{document_id}", "DELETE").code, 200)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["goods_transfers"], [])
        self.assertEqual(details["waybills"][0]["outbound_containers"], [])
        self.assertEqual(details["sales"][0]["delivered_weight_kg"], "0")
        self.assertEqual(self.request(f"/api/orders/1/sales/{sale_id}", "PATCH", body(sale), headers).code, 200)
        request["containers"].append({"container_number": "BOX5"})
        response = self.request(path, "POST", body(request), headers)
        self.assertEqual(response.code, 201)
        full_id = json.loads(response.read())["document_id"]
        pdf = PdfReader(io.BytesIO(self.request(f"/api/orders/1/related-documents/{full_id}/content").read()))
        self.assertEqual(len(pdf.pages), 1)
        text = pdf.pages[0].extract_text()
        for expected in ("单号", "BL-1", "615", "675"):
            self.assertIn(expected, text)
        self.assertNotIn("BOX0", text)
        self.assertEqual(len(json.loads(self.request("/api/orders/1/documents").read())["goods_transfers"][0]["containers"]), 6)

    def test_excel_customs_manifest_uses_cross_sheet_pair_layout(self):
        workbook = Workbook()
        summary = workbook.active
        summary.title = "汇总表"
        for row in (
            ("提单号", "BL-CUSTOMS"),
            ("总毛重：", 30030),
            ("总皮重：", 30),
            ("总净重：", 30000),
            ("总包数：", 1500),
            ("溢/短包数：", "", "", -2),
            ("净重盈（+）/亏（-）： + 20千克",),
        ):
            summary.append(row)
        weights = workbook.create_sheet("衡重记录")
        for row in (
            ("箱号", "毛重", "皮重", "净重", "箱号", "毛重", "皮重", "净重"),
            ("ABCD0000001", 10010, 10, 10000, "EFGH0000002", 20020, 20, 20000),
            ("小计", "箱数", "毛重", "", "皮重", "", "净重", ""),
        ):
            weights.append(row)
        packages = workbook.create_sheet("包装数量记录")
        for row in (
            ("提单号", "BL-CUSTOMS"),
            ("箱号", "包装类型", "包数", "箱号", "包装类型", "包数"),
            ("ABCD0000001", "塑料包装", 500, "EFGH0000002", "塑料包装", 1000),
        ):
            packages.append(row)
        content = io.BytesIO()
        workbook.save(content)
        workbook.close()

        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "warehouse_manifest"},
        ):
            analysis = excel_analysis.build_excel_analysis(content.getvalue())

        self.assertEqual(analysis["category"], "warehouse_manifest")
        receipt = analysis["warehouse_receipt"]
        self.assertEqual(receipt["bl_number"], "BL-CUSTOMS")
        self.assertEqual(
            (receipt["total_gross_weight"], receipt["total_net_weight"],
             receipt["total_package_count"]),
            ("30030", "30000", "1500"),
        )
        self.assertEqual(receipt["package_variance"], "-2")
        self.assertEqual(receipt["net_weight_variance"], "20")
        self.assertEqual(
            [container["package_count"] for container in receipt["containers"]],
            ["500", "1000"],
        )

    def test_origin_certificate_table_text_populates_waybill_fields(self):
        text = """CERTIFICATE OF ORIGIN
B/L NO: BL-COO-123
Vessel Name/Voy. No: MV EXAMPLE 123N
Port of loading: EXAMPLE PORT
INV:
GWT:
5X40HC
5 CONTAINERS
5201000001
COTTON
CONTAINERS
TEST/062030
550 BALES
NET:
DATE:
100,000
KGS
11/5/2030
13. Declaration by the Exporter:
EXAMPLE PORT : 12/5/2030
"""
        parsed = pdf_analysis.analyze_shipping_document_text(text)
        self.assertEqual(parsed["fields"]["VOYAGE_NUMBER"], "MV EXAMPLE 123N")
        self.assertEqual(parsed["fields"]["COO_INOVICE_NUMBER"], "TEST/062030")
        self.assertEqual(parsed["fields"]["COO_INVOICE_DATE"], "11/5/2030")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        bill = db_manager.create_order_related_document(1, 1, "bill.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(
            bill["id"], 1, 1,
            pdf_analysis.analyze_shipping_document_text(
                "BILL OF LADING\nB/L No: BL-COO-123\nNet Weight: 100 KGS"
            ),
        )
        origin = db_manager.create_order_related_document(1, 1, "origin.png", "image/png", b"image")
        db_manager.update_order_related_analysis(origin["id"], 1, 1, parsed)
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual(waybill["VOYAGE_NUMBER"], "MV EXAMPLE 123N")
        self.assertEqual(waybill["COO_INOVICE_NUMBER"], "TEST/062030")
        self.assertEqual(waybill["COO_INVOICE_DATE"], "11/5/2030")
        self.assertEqual(waybill["BL_NET_WEIGHT"], "100")
        self.assertEqual(set(waybill["related_document_ids"]), {bill["id"], origin["id"]})

        ambiguous = pdf_analysis.analyze_shipping_document_text(
            """CERTIFICATE OF ORIGIN
B/L NO: BL-COO-123
Vessel Name/Voy. No:
INV:
AAA/123
BBB/456
DATE:
11/5/2026
12/5/2026
13. Declaration by the Exporter:
"""
        )
        for field in ("VOYAGE_NUMBER", "COO_INOVICE_NUMBER", "COO_INVOICE_DATE"):
            self.assertNotIn(field, ambiguous["fields"])
        invoice_only = pdf_analysis.analyze_shipping_document_text(
            "CERTIFICATE OF ORIGIN\nINV: INV/123\n13. Declaration"
        )["fields"]
        self.assertEqual(invoice_only["COO_INOVICE_NUMBER"], "INV/123")
        ambiguous_dates = pdf_analysis.analyze_shipping_document_text(
            "CERTIFICATE OF ORIGIN\nINV: INV/123\nDATE:\n"
            "11/5/2026\n12/5/2026\n13. Declaration"
        )["fields"]
        self.assertEqual(ambiguous_dates["COO_INOVICE_NUMBER"], "INV/123")
        self.assertNotIn("COO_INVOICE_DATE", ambiguous_dates)
        other = db_manager.create_order_related_document(1, 1, "other.png", "image/png", b"image")
        db_manager.update_order_related_analysis(other["id"], 1, 1, ambiguous)
        unchanged = db_manager.list_waybills(1, 1)[0]
        for field in ("VOYAGE_NUMBER", "COO_INOVICE_NUMBER", "COO_INVOICE_DATE"):
            self.assertEqual(unchanged[field], waybill[field])

    def test_existing_origin_certificate_backfill_runs_once(self):
        text = """CERTIFICATE OF ORIGIN
B/L No: BL-OLD-COO
Vessel Name/Voy. No: MV COTTON 123N
INV: INV/123
DATE: 11/5/2026
13. Declaration
"""
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (2, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "origin.png", "image/png", b"image")
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "certificate_of_origin",
            "fields": {"BL_NUMBER": "BL-OLD-COO", "VOYAGE_NUMBER": "MV"},
            "text": text,
        })
        db_manager.bind_order_document(1, 1, document["id"], "create", "BL-OLD-COO")
        db_manager.update_waybill(1, 1, "BL-OLD-COO", {
            "VOYAGE_NUMBER": "old", "COO_INOVICE_NUMBER": "old",
            "COO_INVOICE_DATE": "old", "BL_NET_WEIGHT": "500",
        })
        db_manager.create_order_related_document(
            2, 2, "other-origin.png", "image/png", b"image",
            {"category": "certificate_of_origin", "text": text},
        )
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "DELETE FROM data_migrations WHERE name = 'origin_certificate_voyage_invoice_v1'"
            )
        db_manager.initialize_database()
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual(waybill["VOYAGE_NUMBER"], "MV COTTON 123N")
        self.assertEqual(waybill["COO_INOVICE_NUMBER"], "INV/123")
        self.assertEqual(waybill["COO_INVOICE_DATE"], "11/5/2026")
        self.assertEqual(waybill["BL_NET_WEIGHT"], "500")
        self.assertEqual(db_manager.list_waybills(2, 2), [])
        db_manager.update_waybill(1, 1, "BL-OLD-COO", {"VOYAGE_NUMBER": "manual"})
        db_manager.initialize_database()
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["VOYAGE_NUMBER"], "manual")

    def test_legacy_waybill_migration_preserves_documents(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("DROP TABLE waybill_documents")
            connection.execute("DROP TABLE waybills")
            connection.execute(
                """CREATE TABLE waybills (
                   id INTEGER PRIMARY KEY, order_id INTEGER, related_document_id INTEGER,
                   BL_NUMBER TEXT, BL_NET_WEIGHT TEXT, created_at TEXT, updated_at TEXT)"""
            )
            connection.executemany(
                "INSERT INTO waybills VALUES (?, 1, ?, 'BL-OLD', ?, '2026-01-01', '2026-01-01')",
                [(1, 11, "100"), (2, 12, "")],
            )
        db_manager.initialize_database()
        db_manager.initialize_database()
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            columns = {row[1]: row for row in connection.execute("PRAGMA table_info(waybills)")}
            self.assertEqual(columns["BL_NUMBER"][5], 1)
            self.assertEqual(connection.execute(
                "SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER = 'BL-OLD'"
            ).fetchone(), ("100",))
            self.assertEqual(connection.execute(
                "SELECT related_document_id FROM waybill_documents ORDER BY related_document_id"
            ).fetchall(), [(11,), (12,)])

    def test_related_uploads_merge_and_waybill_remains_editable(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)

        boundary = "waybill-boundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="origin.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\norigin\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="bill.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\nbill\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        def recognize(state, thread_id):
            return {"analysis": pdf_analysis.analyze_shipping_document_text({
                b"origin": "CERTIFICATE OF ORIGIN\nCertificate No: COO-1\nB/L No: BL-101",
                b"bill": "BILL OF LADING\nB/L No: BL-101\nNet Weight: 100 KGS",
            }[state["content"]])}
        with patch.object(api_server, "run_document_workflow", side_effect=recognize), \
             patch.object(api_server.threading, "Thread", ImmediateThread):
            response = self.request(
                "/api/orders/1/documents/related_documents", "POST", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        self.assertEqual(response.code, 201)
        documents = json.loads(response.read())["documents"]
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(len(details["waybills"]), 1)
        origin = next(d for d in details["related_documents"] if d["filename"] == "origin.pdf")
        self.assertEqual(origin["binding_status"], "pending")
        self.assertFalse(details["waybills"][0]["COO_NUMBER"])
        self.assertEqual(self.request(
            f"/api/orders/1/related-documents/{origin['id']}/waybill", "PATCH",
            json.dumps({"mode": "existing", "BL_NUMBER": "BL-101"}).encode(),
            {"Content-Type": "application/json"},
        ).code, 200)
        details = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(details["waybills"][0]["COO_NUMBER"], "COO-1")
        self.assertEqual(details["waybills"][0]["BL_NET_WEIGHT"], "100")
        for document in documents:
            self.assertEqual(self.request(
                f"/api/orders/1/related-documents/{document['id']}", "DELETE"
            ).code, 200)
        response = self.request(
            "/api/orders/1/waybills/BL-101", "PATCH",
            json.dumps({"BL_NUMBER": "BL/102", "PHYTOSANITARY_NUMBER": "PHY-1"}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.read())["waybill"]["BL_NUMBER"], "BL/102")
        response = self.request(
            "/api/orders/1/waybills/BL%2F102", "PATCH",
            json.dumps({"VOYAGE_NUMBER": "V-1"}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(response.code, 200)

    def test_contract_uses_order_package_unit_when_waybill_unit_is_missing(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "INSERT INTO suppliers (user_id, short_name, company_name, company_address) "
                "VALUES (1, 'middle', 'Middle Ltd', 'Middle address')"
            )
            connection.executemany(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result, package_unit, intermediary_id)
                   VALUES (1, '', 1, 1000, 'CIF', '{}', '{}', ?, ?)""",
                [("BALES", None), ("CARTONS", 1)],
            )
        document = db_manager.create_order_related_document(
            1, 2, "bill.pdf", "application/pdf", b"pdf"
        )
        db_manager.update_order_related_analysis(
            document["id"], 1, 2,
            {"category": "bill_of_lading", "fields": {
                "BL_NUMBER": "BL-EMPTY", "PACK_UNIT": "",
            }},
        )
        for order_id, unit, types in (
            (1, "BALES", ("purchase_contract",)),
            (2, "CARTONS", ("supplier_intermediary_contract", "intermediary_user_contract")),
        ):
            with self.subTest(order_id=order_id):
                self.assertEqual(
                    self.request(f"/api/orders/{order_id}/documents/purchase_contract", "POST").code,
                    201,
                )
                for document_type in types:
                    response = self.request(
                        f"/api/orders/{order_id}/documents/{document_type}/content"
                    )
                    text = " ".join(
                        page.extract_text() or ""
                        for page in PdfReader(io.BytesIO(response.read())).pages
                    )
                    self.assertIn(f"Packing: In {unit}", " ".join(text.split()))

    def test_contract_uses_latest_updated_waybill_package_unit(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1000, 'CIF', '{}', '{}')"""
            )
        self.assertIsNone(db_manager.get_latest_waybill_pack_unit(1, 1))
        for number, unit in (("BL-1", "BALES"), ("BL-2", "BAGS")):
            document = db_manager.create_order_related_document(
                1, 1, "bill.pdf", "application/pdf", b"pdf"
            )
            db_manager.update_order_related_analysis(
                document["id"], 1, 1,
                {"category": "bill_of_lading", "fields": {
                    "BL_NUMBER": number, "PACK_UNIT": unit,
                }},
            )
        self.assertEqual(db_manager.get_latest_waybill_pack_unit(1, 1), "BAGS")
        db_manager.update_waybill(1, 1, "BL-1", {"PACK_UNIT": ""})
        self.assertEqual(db_manager.get_latest_waybill_pack_unit(1, 1), "")
        db_manager.update_waybill(1, 1, "BL-1", {"PACK_UNIT": "BALES"})
        self.assertEqual(db_manager.get_latest_waybill_pack_unit(1, 1), "BALES")
        self.assertIsNone(db_manager.get_latest_waybill_pack_unit(2, 1))
        generated = self.request("/api/orders/1/documents/purchase_contract", "POST")
        self.assertEqual(generated.code, 201)
        response = self.request("/api/orders/1/documents/purchase_contract/content")
        text = "".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(response.read())).pages)
        self.assertIn("Packing: In BALES", " ".join(text.split()))
        self.assertNotIn("Packing: In BAGS", " ".join(text.split()))

    def test_waybill_invoice_generation_saves_linked_pdf_and_enforces_ownership(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                "INSERT INTO suppliers (user_id, short_name, company_name, company_address) "
                "VALUES (1, 'supplier', 'Seller Ltd', 'Seller address')"
            )
            connection.execute(
                "INSERT INTO suppliers (user_id, short_name, company_name, company_address) "
                "VALUES (1, 'middle', 'Middle Ltd', 'Middle address')"
            )
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result, supplier_id, intermediary_id)
                   VALUES (1, '', 200, 1150, 'CIF', '{}', '{}', 1, 2)"""
            )
        source = db_manager.create_order_related_document(1, 1, "bill.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(source["id"], 1, 1, {
            "category": "bill_of_lading", "fields": {
                "BL_NUMBER": "BL/42", "BL_NET_WEIGHT": "100000", "WEIGHT_UNIT": "KGS",
                "PACK_UNIT": "BALES", "COO_INOVICE_NUMBER": "INV-42",
            },
        })
        path = "/api/orders/1/waybills/BL%2F42/invoices"
        self.assertEqual(self.request(path, "POST").code, 201)
        data = json.loads(self.request("/api/orders/1/documents").read())
        invoices = [d for d in data["related_documents"] if d["category"] == "commercial_invoice"]
        self.assertEqual(len(invoices), 2)
        self.assertTrue(all(d["id"] in data["waybills"][0]["related_document_ids"] for d in invoices))
        for invoice, expected_party, expected_contract in (
            (next(d for d in invoices if "supplier-intermediary" in d["filename"]), "Seller Ltd", "PC-COT-SUP-"),
            (next(d for d in invoices if "intermediary-user" in d["filename"]), "Middle Ltd", "PC-COT-MID-"),
        ):
            response = self.request(f"/api/orders/1/related-documents/{invoice['id']}/content")
            self.assertEqual(response.headers.get_content_type(), "application/pdf")
            text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(response.read())).pages)
            for expected in (expected_party, expected_contract, "BL/42", "115,000.00", "BALES"):
                self.assertIn(expected, text)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE orders SET intermediary_id = NULL WHERE id = 1")
        second = db_manager.create_order_related_document(1, 1, "other.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(second["id"], 1, 1, {
            "category": "bill_of_lading", "fields": {
                "BL_NUMBER": "BL-OTHER", "BL_NET_WEIGHT": "2", "WEIGHT_UNIT": "MT",
                "PACK_UNIT": "BAGS",
            },
        })
        self.assertEqual(self.request("/api/orders/1/waybills/BL-OTHER/invoices", "POST").code, 201)
        by_bill = {w["BL_NUMBER"]: set(w["related_document_ids"]) for w in db_manager.list_waybills(1, 1)}
        self.assertTrue(all(d["id"] in by_bill["BL/42"] for d in invoices))
        self.assertTrue(all(d["id"] not in by_bill["BL-OTHER"] for d in invoices))
        self.assertEqual(self.request(path, "POST").code, 201)
        self.assertEqual(len(db_manager.list_order_related_documents(1, 1)), 6)
        db_manager.update_waybill(1, 1, "BL/42", {"WEIGHT_UNIT": ""})
        self.assertEqual(self.request(path, "POST").code, 400)
        self.assertEqual(len(db_manager.list_order_related_documents(1, 1)), 6)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request(
            "/api/auth", "POST",
            json.dumps({
                "mode": "register", "username": "other_user", "password": "SecretPass123",
                "confirm_password": "SecretPass123",
            }).encode(), {"Content-Type": "application/json"},
        ).code, 201)
        self.assertEqual(self.request(path, "POST").code, 404)
        self.assertEqual(self.request(
            f"/api/orders/1/related-documents/{invoices[0]['id']}/content"
        ).code, 404)

    def test_waybill_packing_lists_are_saved_and_owner_scoped(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.executemany(
                "INSERT INTO suppliers (user_id, short_name, company_name, company_address) VALUES (1, ?, ?, ?)",
                [("seller", "Seller Ltd", "Seller address"), ("middle", "Middle Ltd", "Middle address")],
            )
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result, supplier_id, intermediary_id)
                   VALUES (1, '', 200, 1150, 'CIF', '{}', '{}', 1, 2)"""
            )
        source = db_manager.create_order_related_document(1, 1, "bill.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(source["id"], 1, 1, {
            "category": "bill_of_lading", "fields": {
                "BL_NUMBER": "BL/42", "BL_NET_WEIGHT": "100", "GROSS_WEIGHT": "110",
                "WEIGHT_UNIT": "MT", "PACK_UNIT": "BALES", "PACK_NUMBER": "500",
                "PORT_OF_LOADING": "PORT SUDAN", "PORT_OF_DISCHARGE": "QINGDAO",
            },
        })
        path = "/api/orders/1/waybills/BL%2F42/packing-lists"
        self.assertEqual(self.request(path, "POST").code, 201)
        details = json.loads(self.request("/api/orders/1/documents").read())
        documents = [doc for doc in details["related_documents"] if doc["category"] == "packing_list"]
        self.assertEqual(len(documents), 2)
        self.assertTrue(all(doc["id"] in details["waybills"][0]["related_document_ids"] for doc in documents))
        for document, party, contract in (
            (next(doc for doc in documents if "supplier-intermediary" in doc["filename"]), "Seller Ltd", "PC-COT-SEL-"),
            (next(doc for doc in documents if "intermediary-user" in doc["filename"]), "Middle Ltd", "PC-COT-MID-"),
        ):
            response = self.request(f"/api/orders/1/related-documents/{document['id']}/content")
            self.assertEqual(response.headers.get_content_type(), "application/pdf")
            text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(response.read())).pages)
            for expected in ("Packing List", party, contract, "BL/42", "BALES", "500", "100000", "110000"):
                self.assertIn(expected, text)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("UPDATE orders SET intermediary_id = NULL WHERE id = 1")
        self.assertEqual(self.request(path, "POST").code, 201)
        self.assertEqual(len(db_manager.list_order_related_documents(1, 1)), 4)
        db_manager.update_waybill(1, 1, "BL/42", {"WEIGHT_UNIT": "LB"})
        self.assertEqual(self.request(path, "POST").code, 400)
        self.assertEqual(len(db_manager.list_order_related_documents(1, 1)), 4)
        self.assertEqual(self.request("/api/logout", "POST").code, 200)
        self.assertEqual(self.request(
            "/api/auth", "POST",
            json.dumps({
                "mode": "register", "username": "other_user", "password": "SecretPass123",
                "confirm_password": "SecretPass123",
            }).encode(), {"Content-Type": "application/json"},
        ).code, 201)
        self.assertEqual(self.request(path, "POST").code, 404)
        self.assertEqual(self.request(
            f"/api/orders/1/related-documents/{documents[0]['id']}/content"
        ).code, 404)

    def test_legacy_migration_rejects_conflicts_without_data_loss(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute("DROP TABLE waybill_documents")
            connection.execute("DROP TABLE waybills")
            connection.execute(
                """CREATE TABLE waybills (
                   id INTEGER PRIMARY KEY, order_id INTEGER, related_document_id INTEGER,
                   BL_NUMBER TEXT, BL_NET_WEIGHT TEXT, created_at TEXT, updated_at TEXT)"""
            )
            connection.executemany(
                "INSERT INTO waybills VALUES (?, 1, ?, 'BL-OLD', ?, '2026-01-01', '2026-01-01')",
                [(1, 11, "100"), (2, 12, "200")],
            )
        with self.assertRaisesRegex(ValueError, "conflicting BL_NET_WEIGHT"):
            db_manager.initialize_database()
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM waybills").fetchone()[0], 2)

    def test_image_only_pdf_uses_paddle_ocr(self):
        pdf_bytes = b"%PDF-image-only"
        with patch.object(
            pdf_analysis,
            "extract_pdf_text",
            return_value=(2, ""),
        ), patch.object(
            image_analysis,
            "extract_document_ocr_text",
            return_value=(
                "PHYTOSANITARY CERTIFICATE\n"
                "Certificate No: PSC-2026-11"
            ),
        ), patch.object(
            image_analysis, "extract_phytosanitary_document", return_value={
                "lines": ["PSC-2026-11"], "phyto_parser": {"template": None},
            }
        ), patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "phytosanitary_certificate"},
        ):
            analysis = pdf_analysis.analyze_pdf_shipping_document(pdf_bytes)
        self.assertEqual(analysis["category"], "phytosanitary_certificate")
        self.assertEqual(analysis["text_source"], "ocr")

    def test_image_shipping_document_classification(self):
        text = (
            "CERTIFICATE OF ORIGIN\n"
            "Certificate No.: COO-2026-88\n"
            "Country of Origin: Sudan"
        )
        with patch.object(
            image_analysis, "extract_document_ocr_text", return_value=text
        ), patch.object(
            image_analysis, "extract_coo_document",
            return_value={"pages": [{"document_type": "CERTIFICATE_OF_ORIGIN"}]},
        ), patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "certificate_of_origin"},
        ):
            analysis = image_analysis.analyze_image_shipping_document(
                "origin.png", b"png-content", "en"
            )
        self.assertEqual(analysis["category"], "certificate_of_origin")
        self.assertEqual(analysis["fields"]["document_number"], "COO-2026-88")
        self.assertEqual(analysis["fields"]["country_of_origin"], "Sudan")

    def test_related_ocr_runs_in_background_and_failure_is_terminal(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        started = threading.Event()
        release = threading.Event()
        counter_lock = threading.Lock()
        active = 0
        max_active = 0
        def failed_ocr(state, thread_id):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
                if active == 2:
                    started.set()
            try:
                if not release.wait(5):
                    raise RuntimeError("test timed out")
                raise RuntimeError("OCR failed")
            finally:
                with counter_lock:
                    active -= 1

        boundary = "ocr-test-boundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="bill.png"\r\n'
            "Content-Type: image/png\r\n\r\nimage\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="second.png"\r\n'
            "Content-Type: image/png\r\n\r\nimage\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="third.png"\r\n'
            "Content-Type: image/png\r\n\r\nimage\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        with patch.object(api_server, "run_document_workflow", side_effect=failed_ocr) as analyze:
            try:
                response = self.request(
                    "/api/orders/1/documents/related_documents", "POST", body,
                    {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                )
                self.assertEqual(response.code, 201)
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("/api/health").code, 200)
                pending = json.loads(self.request("/api/orders/1/documents").read())
                self.assertTrue(all(
                    item["analysis_status"] == "pending" for item in pending["related_documents"]
                ))
                release.set()
                deadline = time.monotonic() + 5
                while True:
                    result = json.loads(self.request("/api/orders/1/documents").read())
                    if all(item["analysis_status"] == "failed" for item in result["related_documents"]):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                self.assertEqual(analyze.call_count, 3)
                self.assertEqual(max_active, 2)
                self.assertTrue(all(item["analysis"] is None for item in result["related_documents"]))
            finally:
                release.set()

    def test_ocr_failures_are_not_reported_as_success(self):
        with patch.object(image_analysis, "extract_document_ocr_text", side_effect=RuntimeError("OCR failed")):
            with self.assertRaisesRegex(RuntimeError, "OCR failed"):
                image_analysis.analyze_image_shipping_document("bill.png", b"image", "en")
            with patch.object(pdf_analysis, "extract_pdf_text", return_value=(1, "")):
                with self.assertRaisesRegex(RuntimeError, "OCR failed"):
                    pdf_analysis.analyze_pdf_shipping_document(b"%PDF-test")
        with patch.object(image_analysis, "extract_document_ocr_text", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "no text"):
                image_analysis.analyze_image_shipping_document("bill.png", b"image", "en")
            with patch.object(pdf_analysis, "extract_pdf_text", return_value=(1, "")):
                with self.assertRaisesRegex(pdf_analysis.PdfAnalysisError, "no text"):
                    pdf_analysis.analyze_pdf_shipping_document(b"%PDF-test")
        with patch.object(
            image_analysis, "extract_document_ocr_text",
            side_effect=subprocess.TimeoutExpired("ocr", 300),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                image_analysis.analyze_image_shipping_document("bill.png", b"image", "en")

    def test_document_ocr_timeout_reads_environment_at_request_time(self):
        with patch.dict(image_analysis.os.environ, {
            "DOCUMENT_OCR_TIMEOUT_SECONDS": "321",
            "COO_OCR_TIMEOUT_SECONDS": "654",
        }):
            self.assertEqual(image_analysis.ocr_timeout_seconds(), 321)
            self.assertEqual(image_analysis.ocr_timeout_seconds(True), 654)
        with patch.dict(image_analysis.os.environ, {
            "DOCUMENT_OCR_TIMEOUT_SECONDS": "invalid",
        }):
            with self.assertRaisesRegex(RuntimeError, "DOCUMENT_OCR_TIMEOUT_SECONDS"):
                image_analysis.ocr_timeout_seconds()

    def test_coo_package_fields_are_written_to_linked_waybill(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "origin.png", "image/png", b"image")
        result = certificate_result()
        result["pages"][0]["goods"][0]["description_raw"] = "5 CONTAINERS\n600 BALES"
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN"), result
        )
        db_manager.update_order_related_analysis(document["id"], 1, 1, analysis)
        db_manager.bind_order_document(1, 1, document["id"], "create", "BL-123")
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual((waybill["PACK_NUMBER"], waybill["PACK_UNIT"]), ("600", "BALES"))
        self.assertEqual(
            (waybill["COO_NUMBER"], waybill["COO_INOVICE_NUMBER"], waybill["COO_INVOICE_DATE"]),
            ("COO-123", "INV/123", "11/5/2030"),
        )
        self.assertIn(document["id"], waybill["related_document_ids"])

    def test_document_review_saves_valid_fields_without_resending_ocr(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "bill.pdf", "application/pdf", b"pdf")
        recognized_text = "识别内容\n" * 4000
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "bill_of_lading",
            "fields": {"BL_NUMBER": "BL-123", "BL_NET_WEIGHT": "25000",
                       "PACK_NUMBER": "not-a-number", "PACK_UNIT": "BALES"},
            "text": recognized_text,
            "validation": {"status": "needs_review", "issues": [
                {"type": "invalid_format", "field": "PACK_NUMBER"},
                {"type": "qwen_error", "field": None},
            ]},
        })
        db_manager.update_waybill(1, 1, "BL-123", {
            "BL_NET_WEIGHT": "100", "PACK_NUMBER": "555",
        })
        path = f"/api/orders/1/related-documents/{document['id']}"
        headers = {"Content-Type": "application/json"}
        payload = json.dumps({"summary": "已复核"}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(self.request(path, "PATCH", payload, headers).code, 200)
        stored = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(stored["recognized_text"], recognized_text)
        self.assertEqual(stored["summary"], "已复核")
        self.assertNotIn("PACK_NUMBER", stored["analysis"]["reviewed_fields"])
        waybill = db_manager.list_waybills(1, 1)[0]
        self.assertEqual((waybill["BL_NUMBER"], waybill["BL_NET_WEIGHT"]), ("BL-123", "25000"))
        self.assertEqual(waybill["PACK_NUMBER"], "555")
        self.assertEqual(stored["analysis"]["validation"]["status"], "needs_review")

    def test_document_review_rejects_resubmitted_ocr_text(self):
        self.assertEqual(self.register().code, 201)
        payload = json.dumps({"summary": "", "recognized_text": "not accepted"}).encode()
        with closing(self.request(
            "/api/orders/1/related-documents/1", "PATCH", payload,
            {"Content-Type": "application/json"},
        )) as response:
            self.assertEqual(response.code, 400)

    def test_bill_auto_creation_requires_unambiguous_valid_number(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.executemany(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')""",
                [()] * 5,
            )
        for order_id, number, issues in (
            (1, "BL-123", [{"type": "missing", "field": "PACK_UNIT"}, {"type": "qwen_error", "field": None}]),
            (2, "", [{"type": "missing", "field": "BL_NUMBER"}]),
            (3, "invalid!", [{"type": "invalid_format", "field": "BL_NUMBER"}]),
            (4, "BL-456", [{"type": "conflict", "field": "BL_NUMBER"}]),
            (5, "BL-123", [{"type": "qwen_error", "field": None}]),
        ):
            document = db_manager.create_order_related_document(1, order_id, "bill.pdf", "application/pdf", b"pdf")
            db_manager.update_order_related_analysis(document["id"], 1, order_id, {
                "category": "bill_of_lading",
                "fields": {"BL_NUMBER": number, "PACK_UNIT": "BAD"},
                "validation": {"status": "needs_review", "issues": issues},
            })
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["BL_NUMBER"], "BL-123")
        self.assertFalse(db_manager.list_waybills(1, 1)[0]["PACK_UNIT"])
        for order_id in (2, 3, 4, 5):
            self.assertEqual(db_manager.list_waybills(1, order_id), [])
        conflict = db_manager.list_order_related_documents(1, 5)[0]
        self.assertEqual(conflict["analysis"]["waybill_error"], "bl_number_conflict")

    def test_validation_review_prevents_automatic_waybill_link(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "bill.png", "image/png", b"image")
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "bill_of_lading",
            "fields": {"BL_NUMBER": "BL-123"},
            "validation": {"status": "needs_review", "issues": [{"type": "conflict"}]},
        })
        self.assertEqual(db_manager.list_waybills(1, 1), [])
        stored = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(stored["analysis"]["validation"]["status"], "needs_review")
        db_manager.bind_order_document(1, 1, document["id"], "create", "BL-123")
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["BL_NUMBER"], "BL-123")

    def test_review_bill_does_not_change_an_existing_order_waybill(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        original = db_manager.create_order_related_document(1, 1, "first.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(original["id"], 1, 1, {
            "category": "bill_of_lading",
            "fields": {"BL_NUMBER": "BL-123", "BL_NET_WEIGHT": "100"},
        })
        document = db_manager.create_order_related_document(1, 1, "second.pdf", "application/pdf", b"pdf")
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "bill_of_lading",
            "fields": {"BL_NUMBER": "BL-123", "BL_NET_WEIGHT": "999"},
            "validation": {"status": "needs_review", "issues": [
                {"type": "qwen_error", "field": None},
            ]},
        })
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["BL_NET_WEIGHT"], "100")
        pending = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(pending["binding_status"], "pending")

    def test_related_document_uses_checkpointed_workflow(self):
        from workflows import document_graph as workflow
        from workflows import nodes

        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "bill.png", "image/png", b"image")
        root = Path(self.temp_dir.name)
        with patch.object(workflow, "DATABASE_PATH", root / "workflow.db"), \
             patch.object(nodes, "EXPORT_DIRECTORY", root / "exports"), \
             patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value={
                 "text": "BILL OF LADING\nBL NO: TEST1234", "pages": [],
             }), patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
                 "document_type": "bill_of_lading", "fields": {},
             }):
            api_server.analyze_related_document(1, 1, document["id"], "en")
        stored = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(stored["analysis_status"], "complete")
        self.assertEqual(stored["analysis"]["validation"]["status"], "needs_review")
        self.assertTrue(Path(stored["analysis"]["exports"]["json"]).exists())
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["BL_NUMBER"], "TEST1234")

    def test_existing_coo_reanalysis_runs_once_and_retains_link(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(1, 1, "origin.png", "image/png", b"image")
        db_manager.update_order_related_analysis(document["id"], 1, 1, {
            "category": "certificate_of_origin",
            "fields": {"BL_NUMBER": "BL-123", "VOYAGE_NUMBER": "old"},
            "text": "old reviewed text",
        })
        db_manager.bind_order_document(1, 1, document["id"], "create", "BL-123")
        jobs = db_manager.prepare_origin_certificate_reanalysis()
        self.assertEqual(jobs, [(1, 1, document["id"])])
        pending = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(pending["analysis_status"], "pending")
        self.assertEqual(pending["recognized_text"], "old reviewed text")
        with patch.object(api_server, "run_document_workflow", return_value={"analysis": {
            "category": None, "category_label": "unrecognized", "fields": {},
            "text": "new OCR", "matched": False, "waybill": None, "status": "unrecognized",
        }}), patch.object(image_analysis, "extract_coo_document", return_value=certificate_result()):
            api_server.resume_pending_document_analysis(jobs, "en")
        updated = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(updated["analysis_status"], "complete")
        self.assertEqual(updated["recognized_text"], "old reviewed text")
        self.assertEqual(updated["analysis"]["status"], "recognized")
        self.assertEqual(updated["analysis"]["coo_parser"]["pages"][0]["goods"][0]["hs_code_raw"], "5201000001")
        self.assertEqual(db_manager.list_waybills(1, 1)[0]["VOYAGE_NUMBER"], "MV EXAMPLE 123N")
        self.assertEqual(db_manager.prepare_origin_certificate_reanalysis(), [])

    def test_reanalysis_failure_and_conflicting_bill_do_not_overwrite_existing_link(self):
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        doc = db_manager.create_order_related_document(1, 1, "origin.png", "image/png", b"image")
        original = {"category": "certificate_of_origin", "fields": {
            "BL_NUMBER": "BL-OLD", "VOYAGE_NUMBER": "original"
        }, "text": "old text"}
        db_manager.update_order_related_analysis(doc["id"], 1, 1, original)
        db_manager.bind_order_document(1, 1, doc["id"], "create", "BL-OLD")
        original = db_manager.list_order_related_documents(1, 1)[0]["analysis"]
        jobs = db_manager.prepare_origin_certificate_reanalysis()
        with patch.object(api_server, "run_document_workflow", side_effect=RuntimeError("test failure")):
            api_server.resume_pending_document_analysis(jobs, "en")
        failed = db_manager.list_order_related_documents(1, 1)[0]
        self.assertEqual(failed["analysis_status"], "failed")
        self.assertEqual(failed["analysis"], original)
        self.assertEqual(db_manager.retry_order_related_analysis(doc["id"], 1, 1), "pending")
        with patch.object(api_server, "run_document_workflow", return_value={"analysis": {
            "category": "certificate_of_origin", "fields": {
                "BL_NUMBER": "BL-NEW", "VOYAGE_NUMBER": "different",
            }, "text": "new",
        }}):
            api_server.resume_pending_document_analysis([(1, 1, doc["id"])], "en")
        waybills = db_manager.list_waybills(1, 1)
        self.assertEqual(len(waybills), 1)
        self.assertEqual((waybills[0]["BL_NUMBER"], waybills[0]["VOYAGE_NUMBER"]), ("BL-OLD", "original"))
        self.assertEqual(db_manager.list_order_related_documents(1, 1)[0]["analysis"]["waybill_error"], "bl_number_conflict")

    def test_analysis_worker_start_failure_is_recorded(self):
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                """INSERT INTO orders
                   (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                    supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (1, '', 1, 1, '', '{}', '{}')"""
            )
        document = db_manager.create_order_related_document(
            1, 1, "bill.png", "image/png", b"image"
        )
        with patch.object(api_server.threading.Thread, "start", side_effect=RuntimeError("no threads")):
            result = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(result["related_documents"][0]["id"], document["id"])
        result = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(result["related_documents"][0]["analysis_status"], "failed")
        with patch.object(api_server.threading.Thread, "start", side_effect=RuntimeError("no threads")):
            response = self.request(
                f"/api/orders/1/related-documents/{document['id']}/analysis", "POST"
            )
        self.assertEqual(response.code, 202)
        result = json.loads(self.request("/api/orders/1/documents").read())
        self.assertEqual(result["related_documents"][0]["analysis_status"], "failed")

    def test_retry_failed_ocr_reuses_file_and_rejects_duplicate_or_unauthorized_requests(self):
        path = "/api/orders/1/related-documents/1/analysis"
        self.assertEqual(self.request(path, "POST").code, 401)
        self.assertEqual(self.register().code, 201)
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            for user_id in (1, 2):
                connection.execute(
                    """INSERT INTO orders
                       (user_id, benchmark_source, quantity_tons, supplier_price_usd_per_ton,
                        supplier_quote_basis, pricing_inputs, pricing_result)
                       VALUES (?, '', 1, 1, '', '{}', '{}')""",
                    (user_id,),
                )
        document = db_manager.create_order_related_document(
            1, 1, "bill.png", "image/png", b"original-image"
        )
        other = db_manager.create_order_related_document(
            2, 2, "other.png", "image/png", b"other-image"
        )
        db_manager.fail_order_related_analysis(document["id"], 1, 1)
        db_manager.fail_order_related_analysis(other["id"], 2, 2)
        db_manager.update_order_related_review(document["id"], 1, 1, "review", "manual text")
        self.assertEqual(self.request(
            f"/api/orders/2/related-documents/{other['id']}/analysis", "POST"
        ).code, 404)
        self.assertEqual(self.request(
            f"/api/orders/2/related-documents/{document['id']}/analysis", "POST"
        ).code, 404)
        started = threading.Event()
        release = threading.Event()
        def fail_again(state, thread_id):
            self.assertEqual(state["content"], b"original-image")
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timed out")
            raise RuntimeError("OCR failed again")

        def wait_for_status(status):
            deadline = time.monotonic() + 5
            while True:
                details = json.loads(self.request("/api/orders/1/documents").read())
                current = details["related_documents"][0]
                if current["analysis_status"] == status:
                    return current, details
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

        with patch.object(api_server, "run_document_workflow", side_effect=fail_again) as analyze:
            try:
                self.assertEqual(self.request(path, "POST").code, 202)
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request(path, "POST").code, 409)
                self.assertEqual(analyze.call_count, 1)
                release.set()
                wait_for_status("failed")
            finally:
                release.set()
        recognized = pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING\nB/L No: BL-RETRY\nNet Weight: 100 KGS"
        )
        with patch.object(api_server, "run_document_workflow", return_value={"analysis": recognized}) as analyze:
            self.assertEqual(self.request(path, "POST").code, 202)
            current, details = wait_for_status("complete")
            self.assertEqual(analyze.call_count, 1)
        self.assertEqual(current["id"], document["id"])
        self.assertEqual(current["summary"], "review")
        self.assertEqual(current["recognized_text"], "manual text")
        self.assertEqual(details["waybills"][0]["BL_NUMBER"], "BL-RETRY")
        self.assertEqual(self.request(path, "POST").code, 409)
        self.assertEqual(self.request(
            f"/api/orders/1/related-documents/{document['id']}/content"
        ).read(), b"original-image")
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM order_related_documents WHERE order_id = 1"
            ).fetchone()[0], 1)

    def test_legacy_unavailable_ocr_is_marked_failed_for_retry(self):
        failed = db_manager.create_order_related_document(
            1, 1, "failed.png", "image/png", b"image",
            {"status": "analysis_unavailable"},
        )
        completed = db_manager.create_order_related_document(
            1, 1, "done.png", "image/png", b"image",
            {"status": "unrecognized"},
        )
        db_manager.initialize_database()
        db_manager.initialize_database()
        documents = {
            document["id"]: document
            for document in db_manager.list_order_related_documents(1, 1)
        }
        self.assertEqual(documents[failed["id"]]["analysis_status"], "failed")
        self.assertEqual(documents[completed["id"]]["analysis_status"], "complete")

    def upload(self, filename, content, content_type):
        boundary = "----test-boundary"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
        return self.request(
            "/api/uploads",
            "POST",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

    def test_unauthenticated_api_error_is_json(self):
        response = self.request("/api/uploads?locale=en")
        self.assertEqual(response.code, 401)
        self.assertEqual(response.headers.get_content_type(), "application/json")
        error = json.loads(response.read())["error"]
        self.assertEqual(error["code"], "unauthorized")
        self.assertEqual(error["message"], "Please sign in to continue.")

    def test_public_market_prices_are_available_without_authentication(self):
        def fake_public_json(url):
            if "gold-api.com" in url:
                return {"price": 2345.67}
            if "coingecko.com" in url:
                return {"bitcoin": {"usd": 68000.25}, "ethereum": {"usd": 3500.5}}
            return {
                "chart": {
                    "result": [{"meta": {"regularMarketPrice": 79.96}}]
                }
            }

        def fake_public_html(url, encoding="utf-8"):
            if url == outcall_api.CC_INDEX_PRICES_URL:
                return (
                    "<div class='nd_cotton_block'><div class='nd_block_t'>"
                    "CC Index 3128B</div><div class='nd_block_d'>2026-11-20"
                    "</div><div class='nd_block_p'><span>16881</span> 元/吨"
                    "</div></div>"
                    "<div class='nd_cotton_block'><div class='nd_block_t'>"
                    "CC Index 2227B</div><div class='nd_block_d'>2026-11-20"
                    "</div><div class='nd_block_p'><span>15360</span> 元/吨"
                    "</div></div>"
                    "<div class='nd_cotton_block mgr0'><div class='nd_block_t'>"
                    "CC Index 2129B</div><div class='nd_block_d'>2026-11-20"
                    "</div><div class='nd_block_p'><span>17189</span> 元/吨"
                    "</div></div>"
                )
            if url == outcall_api.SESAME_PRICE_URL:
                return "11月26日，国产芝麻均价为14118元/吨，较上一工作日价格持平。"
            if url == outcall_api.PEANUT_PRICE_URL:
                return "2026年11月26日，国内花生通货米均价为7,971元/吨。"
            if url == outcall_api.PEANUT_MEAL_PRICE_URL:
                return "11月26日，国内花生粕市场主流参考价格为3,150元/吨。"
            return (
                "<table><tr data-currency='美元'>"
                "<td>美元</td><td>666.30</td><td>666.30</td>"
                "<td>669.11</td><td>669.11</td><td>671.31</td>"
                "<td>2026/11/20 09:55:53</td><td>09:55:53</td>"
                "</tr></table>"
            )

        with patch.object(
            outcall_api, "fetch_public_json", side_effect=fake_public_json
        ) as fetch, patch.object(
            outcall_api,
            "fetch_public_text",
            return_value=(
                'var hq_str_nf_CF0="棉花连续,094409,15560.000,15625.000,'
                '15460.000,0.000,15470.000,15475.000,15475.000";'
            ),
        ) as fetch_text:
            with patch.object(
                outcall_api,
                "fetch_public_html",
                side_effect=fake_public_html,
            ) as fetch_html:
                response = self.request("/api/market-prices")

        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(
            result["prices"],
            {
                "gold": 2345.67,
                "btc": 68000.25,
                "eth": 3500.5,
                "ice_cotton": 79.96,
                "zce_cotton": 15470.0,
                "cc_index_3128b": 16881.0,
                "cc_index_2227b": 15360.0,
                "cc_index_2129b": 17189.0,
                "usd_cny": 6.6911,
                "sesame": 14118.0,
                "peanut": 7971.0,
                "peanut_meal": 3150.0,
            },
        )
        self.assertEqual(
            result["asset_currencies"],
            {
                "ice_cotton": "US¢",
                "zce_cotton": "CNY",
                "cc_index_3128b": "CNY",
                "cc_index_2227b": "CNY",
                "cc_index_2129b": "CNY",
                "usd_cny": "CNY",
                "sesame": "CNY",
                "peanut": "CNY",
                "peanut_meal": "CNY",
            },
        )
        self.assertEqual(
            result["asset_dates"],
            {
                "cc_index_3128b": "2026-11-20",
                "cc_index_2227b": "2026-11-20",
                "cc_index_2129b": "2026-11-20",
                "sesame": "2026-11-26",
                "peanut": "2026-11-26",
                "peanut_meal": "2026-11-26",
            },
        )
        self.assertEqual(
            result["derived_prices"]["import_cotton"],
            round(
                (15470 - 100) / 1.09 / 6.6911 / 22.0462
                - 3800 / 6.6911 / 22.0462
                - 1.5,
                2,
            ),
        )
        self.assertEqual(
            result["derived_prices"]["import_sesame"],
            round((14118 - 250) / 1.09 / 6.6911, 2),
        )
        self.assertEqual(
            result["derived_prices"]["import_peanut"],
            round((7971 - 250) / 1.09 / 6.6911, 2),
        )
        self.assertEqual(
            result["derived_prices"]["import_peanut_meal"],
            round((3150 - 250) / 6.6911, 2),
        )
        self.assertIn("updated_at", result)
        self.assertEqual(fetch.call_count, 3)
        fetch_text.assert_called_once()
        self.assertEqual(fetch_html.call_count, 5)

    def test_parse_baiinfo_sesame_price_with_date(self):
        result = outcall_api.parse_sesame_price(
            "11月26日，芝麻市场价格持稳，国产芝麻均价为14,118元/吨。",
            today=date(2026, 11, 26),
        )
        self.assertEqual(result, {"price": 14118.0, "date": "2026-11-26"})

    def test_parse_baiinfo_peanut_price_with_date(self):
        result = outcall_api.parse_peanut_price(
            "2026年11月26日，国内花生通货米均价为7,971元/吨。",
            today=date(2026, 11, 26),
        )
        self.assertEqual(result, {"price": 7971.0, "date": "2026-11-26"})

    def test_parse_baiinfo_peanut_meal_price_with_date(self):
        result = outcall_api.parse_peanut_meal_price(
            "11月26日，国内花生粕市场主流参考价格为3,150元/吨。",
            today=date(2026, 11, 26),
        )
        self.assertEqual(result, {"price": 3150.0, "date": "2026-11-26"})

    def test_product_price_tables_cache_one_quote_per_fetch_day(self):
        today = date.today().isoformat()
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertTrue(
            set(db_manager.PRODUCT_PRICE_TABLES.values()).issubset(tables)
        )
        with patch.object(
            outcall_api,
            "fetch_public_html",
            return_value="11月26日，国产芝麻均价为14118元/吨。",
        ) as fetch:
            first = outcall_api.get_sesame_price()
            second = outcall_api.get_sesame_price()
        self.assertEqual(first["price"], 14118.0)
        self.assertEqual(second, {
            "date": "2026-11-26",
            "price": 14118.0,
            "currency": "CNY",
        })
        fetch.assert_called_once_with(outcall_api.SESAME_PRICE_URL)
        self.assertEqual(
            db_manager.get_daily_product_price("sesame", today)["price"],
            14118.0,
        )

    def test_cc_index_tables_cache_all_quotes_with_one_page_request(self):
        page_html = (
            "<div class='nd_cotton_block'><div class='nd_block_t'>"
            "CC Index 3128B</div><div class='nd_block_d'>2026-11-26"
            "</div><div class='nd_block_p'><span>16881</span> 元/吨"
            "</div></div>"
            "<div class='nd_cotton_block'><div class='nd_block_t'>"
            "CC Index 2227B</div><div class='nd_block_d'>2026-11-26"
            "</div><div class='nd_block_p'><span>15360</span> 元/吨"
            "</div></div>"
            "<div class='nd_cotton_block mgr0'><div class='nd_block_t'>"
            "CC Index 2129B</div><div class='nd_block_d'>2026-11-26"
            "</div><div class='nd_block_p'><span>17189</span> 元/吨"
            "</div></div>"
        )
        with patch.object(
            outcall_api,
            "fetch_public_html",
            return_value=page_html,
        ) as fetch:
            first = outcall_api.get_cc_index_prices()
            second = outcall_api.get_cc_index_prices()
        self.assertEqual(set(first), set(outcall_api.CC_INDEX_ASSETS.values()))
        self.assertEqual(second["cc_index_3128b"]["price"], 16881.0)
        fetch.assert_called_once_with(
            outcall_api.CC_INDEX_PRICES_URL,
            encoding="gbk",
        )

    def test_market_api_failure_returns_translated_error(self):
        with patch.object(
            outcall_api,
            "fetch_public_json",
            side_effect=URLError("upstream unavailable"),
        ), patch.object(
            outcall_api,
            "fetch_public_text",
            side_effect=URLError("upstream unavailable"),
        ), patch.object(
            outcall_api,
            "fetch_public_html",
            side_effect=URLError("upstream unavailable"),
        ):
            response = self.request("/api/market-prices?locale=en")

        self.assertEqual(response.code, 502)
        error = json.loads(response.read())["error"]
        self.assertEqual(error["code"], "market_data_unavailable")
        self.assertEqual(
            error["message"],
            "Prices are temporarily unavailable. Please try again later.",
        )

    def test_market_api_returns_cached_and_available_prices_when_one_source_fails(self):
        db_manager.save_daily_product_price(
            "sesame",
            date.today().isoformat(),
            date.today().isoformat(),
            14118,
            "CNY",
        )

        def fake_public_json(url):
            if "gold-api.com" in url:
                raise URLError("gold unavailable")
            if "coingecko.com" in url:
                return {"bitcoin": {"usd": 68000}, "ethereum": {"usd": 3500}}
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 80}}]}}

        def fake_public_html(url, encoding="utf-8"):
            if url == outcall_api.CC_INDEX_PRICES_URL:
                raise URLError("CC Index unavailable")
            return (
                "<table><tr data-currency='美元'><td>美元</td><td>1</td>"
                "<td>1</td><td>671.31</td></tr></table>"
            )

        with patch.object(
            outcall_api,
            "fetch_public_json",
            side_effect=fake_public_json,
        ), patch.object(
            outcall_api,
            "fetch_public_text",
            return_value=(
                'var hq_str_nf_CF0="棉花连续,0,0,0,0,0,15470,0";'
            ),
        ), patch.object(
            outcall_api,
            "fetch_public_html",
            side_effect=fake_public_html,
        ):
            result = outcall_api.get_market_prices()
        self.assertNotIn("gold", result["prices"])
        self.assertEqual(result["prices"]["sesame"], 14118)
        self.assertEqual(result["prices"]["zce_cotton"], 15470.0)

    def test_public_market_prices_remain_available_when_cc_index_fails(self):
        def fake_public_json(url):
            if "gold-api.com" in url:
                return {"price": 2345.67}
            if "coingecko.com" in url:
                return {"bitcoin": {"usd": 68000.25}, "ethereum": {"usd": 3500.5}}
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 79.96}}]}}

        def fake_public_html(url, encoding="utf-8"):
            if url == outcall_api.CC_INDEX_PRICES_URL:
                raise URLError("CC Index unavailable")
            if url == outcall_api.SESAME_PRICE_URL:
                return "11月26日，国产芝麻均价为14118元/吨。"
            if url == outcall_api.PEANUT_PRICE_URL:
                return "2026年11月26日，国内花生通货米均价7971元/吨。"
            if url == outcall_api.PEANUT_MEAL_PRICE_URL:
                return "11月26日，国内花生粕市场主流参考价格为3150元/吨。"
            return (
                "<table><tr data-currency='美元'>"
                "<td>美元</td><td>666.30</td><td>666.30</td>"
                "<td>669.11</td><td>669.11</td><td>671.31</td>"
                "<td>2026/11/20 09:55:53</td><td>09:55:53</td>"
                "</tr></table>"
            )

        with patch.object(
            outcall_api, "fetch_public_json", side_effect=fake_public_json
        ), patch.object(
            outcall_api,
            "fetch_public_text",
            return_value=(
                'var hq_str_nf_CF0="棉花连续,094409,15560.000,15625.000,'
                '15460.000,0.000,15470.000,15475.000,15475.000";'
            ),
        ), patch.object(
            outcall_api,
            "fetch_public_html",
            side_effect=fake_public_html,
        ):
            result = outcall_api.get_market_prices()

        self.assertEqual(
            set(result["prices"]),
            {
                "gold", "btc", "eth", "ice_cotton", "zce_cotton",
                "usd_cny", "sesame", "peanut", "peanut_meal",
            },
        )
        self.assertEqual(
            result["asset_dates"],
            {
                "sesame": "2026-11-26",
                "peanut": "2026-11-26",
                "peanut_meal": "2026-11-26",
            },
        )

    def test_sudan_cotton_pricing_returns_target_and_quote_evaluation(self):
        fields = {
            "direct_buyer_bid_cny_per_ton": "",
            "buyer_bid_vat_inclusive": "true",
            "domestic_benchmark_cny_per_ton": "15360",
            "benchmark_vat_inclusive": "true",
            "quality_discount_cny_per_ton": "500",
            "quality_discount_basis": "gross",
            "domestic_sales_vat_percent": "9",
            "fx_cny_per_usd": "6.7",
            "duty_percent": "0",
            "import_vat_percent": "9",
            "import_vat_recoverable_percent": "100",
            "quota_cost_cny_per_ton": "4200",
            "quota_recoverable_vat_cny_per_ton": "0",
            "other_nonrecoverable_cost_cny_per_ton": "500",
            "other_recoverable_vat_cny_per_ton": "0",
            "target_profit_cny_per_ton": "300",
            "supplier_quote_usd_per_ton": "1150",
            "supplier_quote_basis": "FOB",
            "ocean_freight_usd_per_ton": "40",
            "insurance_usd_per_ton": "5",
            "other_cif_cost_usd_per_ton": "5",
            "quantity_tons": "100",
        }
        response = self.request(
            "/api/sudan-cotton-pricing",
            "POST",
            json.dumps(fields).encode(),
            {"Content-Type": "application/json"},
        )

        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        net_sales = 14860 / 1.09
        self.assertAlmostEqual(
            result["max_target_cif_cny_per_ton"], net_sales - 5000
        )
        self.assertAlmostEqual(
            result["max_target_cif_usd_per_ton"], (net_sales - 5000) / 6.7
        )
        self.assertAlmostEqual(
            result["max_target_cif_us_cents_per_lb"],
            result["max_target_cif_usd_per_ton"] / 22.0462,
        )
        self.assertAlmostEqual(
            result["break_even_cif_cny_per_ton"], net_sales - 4700
        )
        self.assertAlmostEqual(
            result["supplier_evaluation"]["profit_cny_per_ton"],
            net_sales - 4200 - 500 - 1200 * 6.7,
        )
        self.assertEqual(
            result["supplier_evaluation"]["supplier_quote_usd_per_ton"], 1150
        )
        self.assertEqual(
            result["supplier_evaluation"]["cif_usd_per_ton"], 1200
        )
        self.assertAlmostEqual(
            result["supplier_evaluation"]["cif_us_cents_per_lb"],
            1200 / 22.0462,
        )
        self.assertAlmostEqual(
            result["supplier_evaluation"]["import_vat_paid_cny_per_ton"],
            1200 * 6.7 * 0.09,
        )
        self.assertAlmostEqual(
            result["supplier_evaluation"]["profit_for_quantity_cny"],
            result["supplier_evaluation"]["profit_cny_per_ton"] * 100,
        )
        self.assertEqual(len(result["scenarios"]["supplier_quote"]), 5)

        fields["direct_buyer_bid_cny_per_ton"] = "16000"
        response = self.request(
            "/api/sudan-cotton-pricing",
            "POST",
            json.dumps(fields).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        actual_bid_net = 16000 / 1.09
        self.assertAlmostEqual(
            result["max_target_cif_cny_per_ton"], actual_bid_net - 5000
        )
        self.assertAlmostEqual(
            result["scenarios"]["domestic_price"][1]["max_target_cif_usd_per_ton"],
            (actual_bid_net - 5000) / 6.7,
        )

        fields["direct_buyer_bid_cny_per_ton"] = ""
        fields["quality_discount_basis"] = "net"
        fields["duty_percent"] = "5"
        fields["import_vat_recoverable_percent"] = "50"
        fields["supplier_quote_usd_per_ton"] = ""
        response = self.request(
            "/api/sudan-cotton-pricing",
            "POST",
            json.dumps(fields).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        cost_factor = 1 + 0.05 + (1 - 0.5) * 0.09 * (1 + 0.05)
        self.assertAlmostEqual(
            result["max_target_cif_cny_per_ton"],
            (15360 / 1.09 - 500 - 5000) / cost_factor,
        )

    def test_product_purchase_pricing_uses_product_vat_without_quota_cost(self):
        for product, vat_percent in (
            ("sesame", 9),
            ("peanut", 9),
            ("peanut_meal", 0),
        ):
            with self.subTest(product=product):
                fields = {
                    "product": product,
                    "domestic_benchmark_cny_per_ton": "10900",
                    "fx_cny_per_usd": "10",
                    "quality_discount_cny_per_ton": "0",
                    "duty_percent": "0",
                    "import_vat_recoverable_percent": "100",
                    "other_nonrecoverable_cost_cny_per_ton": "100",
                    "other_recoverable_vat_cny_per_ton": "0",
                    "target_profit_cny_per_ton": "500",
                    "supplier_quote_usd_per_ton": "900",
                    "supplier_quote_basis": "CIF",
                    "ocean_freight_usd_per_ton": "0",
                    "insurance_usd_per_ton": "0",
                    "other_cif_cost_usd_per_ton": "0",
                    "quantity_tons": "20",
                }
                response = self.request(
                    "/api/product-pricing",
                    "POST",
                    json.dumps(fields).encode(),
                    {"Content-Type": "application/json"},
                )

                self.assertEqual(response.code, 200)
                result = json.loads(response.read())
                net_sales = 10900 / (1 + vat_percent / 100)
                self.assertEqual(result["inputs"]["product"], product)
                self.assertEqual(
                    result["inputs"]["domestic_sales_vat_percent"],
                    vat_percent,
                )
                self.assertEqual(
                    result["inputs"]["import_vat_percent"],
                    vat_percent,
                )
                self.assertEqual(
                    result["inputs"]["quota_cost_cny_per_ton"],
                    0,
                )
                self.assertEqual(result["scenarios"]["quota"], [])
                self.assertAlmostEqual(
                    result["max_target_cif_cny_per_ton"],
                    net_sales - 600,
                )
                self.assertAlmostEqual(
                    result["supplier_evaluation"]["profit_cny_per_ton"],
                    net_sales - 9100,
                )

    def test_sudan_cotton_pricing_rejects_invalid_recoverability(self):
        fields = {
            "direct_buyer_bid_cny_per_ton": "",
            "buyer_bid_vat_inclusive": "true",
            "domestic_benchmark_cny_per_ton": "15360",
            "benchmark_vat_inclusive": "true",
            "quality_discount_cny_per_ton": "500",
            "quality_discount_basis": "gross",
            "domestic_sales_vat_percent": "9",
            "fx_cny_per_usd": "6.7",
            "duty_percent": "0",
            "import_vat_percent": "9",
            "import_vat_recoverable_percent": "101",
            "quota_cost_cny_per_ton": "4200",
            "quota_recoverable_vat_cny_per_ton": "0",
            "other_nonrecoverable_cost_cny_per_ton": "500",
            "other_recoverable_vat_cny_per_ton": "0",
            "target_profit_cny_per_ton": "300",
            "supplier_quote_usd_per_ton": "",
            "supplier_quote_basis": "CIF",
            "ocean_freight_usd_per_ton": "0",
            "insurance_usd_per_ton": "0",
            "other_cif_cost_usd_per_ton": "0",
            "quantity_tons": "",
        }
        response = self.request(
            "/api/sudan-cotton-pricing?locale=en",
            "POST",
            json.dumps(fields).encode(),
            {"Content-Type": "application/json"},
        )

        self.assertEqual(response.code, 400)
        error = json.loads(response.read())["error"]
        self.assertEqual(error["code"], "invalid_pricing_input")
        self.assertIn("recoverable shares", error["message"])

    def test_market_history_returns_yahoo_ohlc_candles(self):
        history = {
            "chart": {
                "result": [
                    {
                        "timestamp": [1735693200, 1735779600, 1735866000],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [100.0, 102.0, None],
                                    "high": [104.0, 106.0, None],
                                    "low": [99.0, 101.0, None],
                                    "close": [103.0, 105.0, None],
                                }
                            ]
                        },
                    }
                ]
            }
        }
        with patch.object(
            outcall_api, "fetch_public_json", return_value=history
        ) as fetch:
            response = self.request("/api/market-history?asset=btc&locale=en")

        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        self.assertEqual(result["asset"], "btc")
        self.assertEqual(result["currency"], "USD")
        self.assertIn("BTC-USD", fetch.call_args.args[0])
        self.assertEqual(
            result["prices"],
            [
                {
                    "date": "2025-01-01",
                    "price": 103.0,
                    "open": 100.0,
                    "high": 104.0,
                    "low": 99.0,
                    "close": 103.0,
                },
                {
                    "date": "2025-01-02",
                    "price": 105.0,
                    "open": 102.0,
                    "high": 106.0,
                    "low": 101.0,
                    "close": 105.0,
                },
            ],
        )

    def test_market_history_reads_sina_cotton_ohlc_candles(self):
        history = (
            'var _gvHistoryData([{"d":"2026-11-18","o":"15490.000",'
            '"h":"15520.000","l":"15480.000","c":"15500.000"},'
            '{"d":"2026-11-19","o":"15500.000","h":"15580.000",'
            '"l":"15490.000","c":"15550.000"}]);'
        )
        with patch.object(
            outcall_api, "fetch_public_text", return_value=history
        ):
            response = self.request("/api/market-history?asset=zce_cotton")

        self.assertEqual(response.code, 200)
        result = json.loads(response.read())
        self.assertEqual(result["currency"], "CNY")
        self.assertEqual(
            result["prices"],
            [
                {
                    "date": "2026-11-18",
                    "price": 15500.0,
                    "open": 15490.0,
                    "high": 15520.0,
                    "low": 15480.0,
                    "close": 15500.0,
                },
                {
                    "date": "2026-11-19",
                    "price": 15550.0,
                    "open": 15500.0,
                    "high": 15580.0,
                    "low": 15490.0,
                    "close": 15550.0,
                },
            ],
        )

    def test_market_history_rejects_unknown_assets(self):
        response = self.request("/api/market-history?asset=unknown&locale=en")
        self.assertEqual(response.code, 400)
        self.assertEqual(
            json.loads(response.read())["error"]["code"],
            "invalid_market_asset",
        )

    def test_ai_analysis_requires_server_configuration(self):
        self.assertEqual(self.register().code, 201)
        upload_response = self.upload("notes.txt", b"Private file contents", "text/plain")
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch.object(ai_analysis, "AI_API_KEY", ""), patch.object(
            ai_analysis, "AI_MODEL", ""
        ):
            response = self.request(
                f"/api/uploads/{upload_id}/ai-analysis",
                "POST",
            )

        self.assertEqual(response.code, 503)
        self.assertEqual(
            json.loads(response.read())["error"]["code"],
            "ai.not_configured",
        )

    def test_ai_analysis_requires_authentication(self):
        response = self.request("/api/uploads/1/ai-analysis", "POST")
        self.assertEqual(response.code, 401)
        self.assertEqual(
            json.loads(response.read())["error"]["code"],
            "unauthorized",
        )

    def test_ai_provider_uses_openai_compatible_chat_completions(self):
        response = io.BytesIO(
            json.dumps(
                {
                    "choices": [
                        {"message": {"content": "Summary from provider."}}
                    ]
                }
            ).encode()
        )
        messages = [{"role": "user", "content": "Analyze this document."}]
        with patch.object(ai_analysis, "AI_API_BASE_URL", "https://ai.example/v1"), patch.object(
            ai_analysis, "AI_API_KEY", "server-secret"
        ), patch.object(
            ai_analysis, "AI_MODEL", "test-model"
        ), patch.object(
            ai_analysis, "urlopen", return_value=response
        ) as open_url:
            result = ai_analysis.request_ai_completion(messages)

        request = open_url.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(result, "Summary from provider.")
        self.assertEqual(request.full_url, "https://ai.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer server-secret")
        self.assertEqual(payload, {"model": "test-model", "messages": messages})

    def test_ai_analysis_sends_extracted_text_and_returns_model_result(self):
        self.assertEqual(self.register().code, 201)
        content = b"Quarterly sales increased by 12 percent."
        upload_response = self.upload("report.txt", content, "text/plain")
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch.object(ai_analysis, "AI_API_KEY", "test-key"), patch.object(
            ai_analysis, "AI_MODEL", "test-model"
        ), patch.object(
            ai_analysis,
            "request_ai_completion",
            return_value="Summary: sales increased.",
        ) as complete:
            response = self.request(
                f"/api/uploads/{upload_id}/ai-analysis",
                "POST",
            )

        self.assertEqual(response.code, 200)
        result = json.loads(response.read())["analysis"]
        self.assertEqual(result["type"], "ai")
        self.assertEqual(result["text"], "Summary: sales increased.")
        self.assertEqual(result["model"], "test-model")
        self.assertIn("analyzed_at", result)
        self.assertIn(content.decode(), complete.call_args.args[0][1]["content"])

        details = json.loads(self.request(f"/api/uploads/{upload_id}").read())
        self.assertEqual(details["ai_analysis"], result)

    def test_ai_analysis_sends_supported_image_as_data_url(self):
        self.assertEqual(self.register().code, 201)
        upload_response = self.upload("chart.png", b"png bytes", "image/png")
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch.object(ai_analysis, "AI_API_KEY", "test-key"), patch.object(
            ai_analysis, "AI_MODEL", "vision-model"
        ), patch.object(
            ai_analysis,
            "request_ai_completion",
            return_value="A chart.",
        ) as complete:
            response = self.request(
                f"/api/uploads/{upload_id}/ai-analysis",
                "POST",
            )

        self.assertEqual(response.code, 200)
        image_content = complete.call_args.args[0][1]["content"]
        self.assertIn("棉花质检报告", image_content[0]["text"])
        self.assertIn("断裂比强度", image_content[0]["text"])
        self.assertEqual(
            image_content[1]["image_url"]["url"],
            "data:image/png;base64,cG5nIGJ5dGVz",
        )

    def test_ai_analysis_extracts_all_excel_sheet_content(self):
        self.assertEqual(self.register().code, 201)
        workbook = io.BytesIO()
        pd.DataFrame({"value": [1, 2], "label": ["a", "b"]}).to_excel(
            workbook,
            index=False,
        )
        upload_response = self.upload(
            "sample.xlsx",
            workbook.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch.object(ai_analysis, "AI_API_KEY", "test-key"), patch.object(
            ai_analysis, "AI_MODEL", "test-model"
        ), patch.object(
            ai_analysis,
            "request_ai_completion",
            return_value="Two rows.",
        ) as complete:
            response = self.request(
                f"/api/uploads/{upload_id}/ai-analysis",
                "POST",
            )

        self.assertEqual(response.code, 200)
        document = complete.call_args.args[0][1]["content"]
        self.assertIn("value,label", document)
        self.assertIn("1,a", document)
        self.assertIn("2,b", document)

    def test_ai_analysis_rejects_text_over_configured_limit(self):
        self.assertEqual(self.register().code, 201)
        upload_response = self.upload("report.txt", b"123456", "text/plain")
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch.object(ai_analysis, "AI_API_KEY", "test-key"), patch.object(
            ai_analysis, "AI_MODEL", "test-model"
        ), patch.object(
            ai_analysis, "AI_MAX_INPUT_CHARS", 5
        ), patch.object(
            ai_analysis, "request_ai_completion"
        ) as complete:
            response = self.request(
                f"/api/uploads/{upload_id}/ai-analysis",
                "POST",
            )

        self.assertEqual(response.code, 413)
        self.assertEqual(
            json.loads(response.read())["error"]["code"],
            "ai.input_too_large",
        )
        complete.assert_not_called()

    def test_register_upload_analyze_download_and_delete(self):
        response = self.register()
        self.assertEqual(response.code, 201)
        self.assertEqual(
            response.headers.get("Access-Control-Allow-Origin"),
            "http://127.0.0.1:5500",
        )
        self.assertTrue(json.loads(self.request("/api/session").read())["authenticated"])

        content = b"hello API\nsecond line"
        upload_response = self.upload("notes.txt", content, "text/plain")
        self.assertEqual(upload_response.code, 201)
        upload_id = json.loads(upload_response.read())["upload"]["id"]

        details = json.loads(self.request(f"/api/uploads/{upload_id}").read())
        self.assertEqual(details["preview"], {"type": "text", "text": content.decode()})
        analysis = json.loads(
            self.request(f"/api/uploads/{upload_id}?analyze=1").read()
        )["analysis"]
        self.assertEqual(
            analysis,
            {
                "type": "text",
                "line_count": 2,
                "character_count": 21,
                "word_count": 4,
            },
        )
        self.assertEqual(
            self.request(f"/api/uploads/{upload_id}/content?download=1").read(),
            content,
        )

        deleted = self.request(f"/api/uploads/{upload_id}", "DELETE")
        self.assertEqual(json.loads(deleted.read()), {"ok": True})
        self.assertEqual(self.request("/api/logout", "POST").code, 200)

    def test_excel_analysis_is_json_data(self):
        self.assertEqual(self.register().code, 201)
        workbook = io.BytesIO()
        pd.DataFrame({"value": [1, 2], "label": ["a", None]}).to_excel(
            workbook, index=False
        )
        upload_response = self.upload(
            "sample.xlsx",
            workbook.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        upload_id = json.loads(upload_response.read())["upload"]["id"]
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "unknown"},
        ):
            response = self.request(f"/api/uploads/{upload_id}?analyze=1")
        result = json.loads(response.read())
        analysis = result["analysis"]
        self.assertEqual(analysis["type"], "excel")
        self.assertIsNone(result["cotton_quotation_import"])
        self.assertEqual(analysis["sheets"][0]["preview"]["columns"], ["value", "label"])
        self.assertEqual(analysis["sheets"][0]["rows"], 2)


if __name__ == "__main__":
    unittest.main()
