from contextlib import closing
from email.message import EmailMessage
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook
from reportlab.pdfgen.canvas import Canvas

import db_manager
from docs_analysis import excel_analysis
from business_managers import mail_attachments
from business_managers import mail_manager
from mail_server import mail_server


class MailAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "test.db"
        database_patch = patch.object(db_manager, "DATABASE_PATH", self.database)
        database_patch.start()
        self.addCleanup(database_patch.stop)
        db_manager.initialize_database()
        with closing(sqlite3.connect(self.database)) as c, c:
            c.executemany(
                """INSERT INTO users (id, username, password_salt, password_hash,
                   mail_address, mail_address_verified) VALUES (?, ?, X'01', X'02', ?, 1)""",
                [(1, "one", "one@example.com"), (2, "two", "two@example.com")],
            )
            c.execute(
                """INSERT INTO suppliers (id, user_id, short_name, company_name, company_address)
                   VALUES (1, 1, 'supplier', 'Supplier', 'Address')"""
            )
            c.executemany(
                """INSERT INTO orders (id, user_id, benchmark_source, quantity_tons,
                   supplier_price_usd_per_ton, supplier_quote_basis, pricing_inputs, pricing_result)
                   VALUES (?, ?, 'manual', 10, 1000, 'CIF', '{}', '{}')""",
                [(1, 1), (2, 2)],
            )
            c.executemany(
                "INSERT INTO waybills (BL_NUMBER, order_id) VALUES (?, ?)",
                [("BL-100", 1), ("BL-OTHER", 2)],
            )
            db_manager.initialize_mail_tables(c)
        self.read_key = self.scalar("SELECT mail_read_key FROM users WHERE id=1")

    def scalar(self, sql, args=()):
        with closing(sqlite3.connect(self.database)) as c:
            return c.execute(sql, args).fetchone()[0]

    def save(self, filename="document.pdf", content=b"document", uid=None):
        uid = uid or str(self.scalar("SELECT count(*) + 1 FROM received_emails"))
        message = EmailMessage()
        message["From"] = "one@example.com"
        message.set_content("body\n" + self.read_key)
        message.add_attachment(content, maintype="application", subtype="octet-stream", filename=filename)
        mail_server.save_message(self.database, "inbox@example.com", "1", uid, message.as_bytes())
        with closing(sqlite3.connect(self.database)) as c:
            return c.execute(
                "SELECT email_id, id FROM received_email_attachments ORDER BY id DESC LIMIT 1"
            ).fetchone()

    def analysis(self, number="BL-100", category="bill_of_lading"):
        return {
            "category": category, "fields": {"BL_NUMBER": number, "BL_NET_WEIGHT": "12000"},
            "waybill": {"BL_NUMBER": number, "BL_NET_WEIGHT": "12000"},
            "text": "recognized",
        }

    def process(self, attachment_id, analysis):
        with patch.object(mail_attachments, "analyze", return_value=(analysis, [])):
            mail_attachments.process_one(self.database, attachment_id)

    def test_real_pdf_is_classified_and_imported_once(self):
        output = BytesIO()
        canvas = Canvas(output)
        for index, line in enumerate(["BILL OF LADING", "B/L No: BL-100", "Net Weight: 12000 KGS"]):
            canvas.drawString(40, 750 - index * 30, line)
        canvas.save()
        email_id, attachment_id = self.save(content=output.getvalue())
        mail_attachments.process_pending(self.database)
        mail_attachments.process_pending(self.database)
        self.assertEqual(self.scalar("SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER='BL-100'"), "12000")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM waybill_documents"), 1)
        item = mail_manager.get_email(1, email_id)["attachments"][0]
        self.assertEqual((item["status"], item["order_id"]), ("linked", 1))

    def test_unmatched_and_foreign_waybill_require_manual_selection(self):
        email_id, attachment_id = self.save()
        self.process(attachment_id, self.analysis("BL-OTHER", "certificate_of_origin"))
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.associate(2, email_id, attachment_id, 2, "BL-OTHER")
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.associate(1, email_id, attachment_id, 2, "BL-OTHER")
        mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100")
        mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 1)
        self.assertEqual(self.scalar("SELECT BL_NUMBER FROM waybill_documents"), "BL-100")
        stored = json.loads(self.scalar("SELECT analysis_json FROM order_related_documents"))
        self.assertEqual(stored["fields"]["BL_NUMBER"], "BL-100")
        self.assertEqual(mail_manager.list_emails(2), [])

    def test_bill_links_to_owned_order_without_existing_waybill(self):
        email_id, attachment_id = self.save()
        self.process(attachment_id, self.analysis("BL-NEW"))
        with self.assertRaises(mail_attachments.AttachmentError) as error:
            mail_attachments.associate(1, email_id, attachment_id, 2)
        self.assertEqual(str(error.exception), "not_found")
        with self.assertRaises(mail_attachments.AttachmentError) as error:
            mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100")
        self.assertEqual(str(error.exception), "bl_number_mismatch")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        mail_attachments.associate(1, email_id, attachment_id, 1)
        mail_attachments.associate(1, email_id, attachment_id, 1)
        self.assertEqual(self.scalar("SELECT order_id FROM waybills WHERE BL_NUMBER='BL-NEW'"), 1)
        self.assertEqual(self.scalar("SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER='BL-NEW'"), "12000")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 1)
        self.assertEqual(self.scalar("SELECT BL_NUMBER FROM waybill_documents"), "BL-NEW")
        self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["order_id"], 1)

    def test_bill_conflict_and_missing_number_do_not_create_documents(self):
        for number, expected in (("BL-OTHER", "bl_number_conflict"), ("", "missing_bl_number")):
            with self.subTest(number=number):
                email_id, attachment_id = self.save()
                self.process(attachment_id, self.analysis(number))
                with self.assertRaises(mail_attachments.AttachmentError) as error:
                    mail_attachments.associate(1, email_id, attachment_id, 1)
                self.assertEqual(str(error.exception), expected)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM waybill_documents"), 0)

    def test_certificate_still_requires_owned_waybill_selection(self):
        email_id, attachment_id = self.save()
        self.process(attachment_id, self.analysis("BL-NEW", "certificate_of_origin"))
        with self.assertRaises(mail_attachments.AttachmentError) as error:
            mail_attachments.associate(1, email_id, attachment_id, 1)
        self.assertEqual(str(error.exception), "missing_bl_number")
        with self.assertRaises(mail_attachments.AttachmentError) as error:
            mail_attachments.associate(1, email_id, attachment_id, 1, "BL-NEW")
        self.assertEqual(str(error.exception), "not_found")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)

    def test_edit_recognized_bill_then_link_uses_corrected_values(self):
        email_id, attachment_id = self.save()
        self.process(attachment_id, self.analysis(""))
        result = mail_attachments.get_analysis(1, email_id, attachment_id)
        result["fields"].update(BL_NUMBER="BL-100", BL_NET_WEIGHT="15000")
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.get_analysis(2, email_id, attachment_id)
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.save_analysis(1, email_id + 1, attachment_id, result["revision"], result["fields"], None)
        mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], None)
        self.assertTrue(mail_manager.get_email(1, email_id)["attachments"][0]["manually_reviewed"])
        with self.assertRaisesRegex(mail_attachments.AttachmentError, "analysis_changed"):
            mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], None)
        mail_attachments.process_pending(self.database)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        mail_attachments.associate(1, email_id, attachment_id, 1)
        self.assertEqual(self.scalar("SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER='BL-100'"), "15000")
        stored = json.loads(self.scalar("SELECT analysis_json FROM order_related_documents"))
        self.assertEqual(stored["fields"]["BL_NUMBER"], "BL-100")
        self.assertEqual(stored["waybill"]["BL_NET_WEIGHT"], "15000")
        self.assertEqual(stored["text"], "recognized")
        with self.assertRaisesRegex(mail_attachments.AttachmentError, "analysis_unavailable"):
            mail_attachments.get_analysis(1, email_id, attachment_id)

    def test_suggested_bill_number_requires_manual_confirmation(self):
        email_id, attachment_id = self.save()
        analysis = mail_attachments.pdf_analysis.analyze_shipping_document_text(
            "BILL OF LADING NUMBER\nSHIPPING DOCUMENT\nBILL OF LADING\n"
            "NO ORIGINAL DOCUMENTS ISSUED\nBL-100\nCONSIGNEE"
        )
        self.process(attachment_id, analysis)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        result = mail_attachments.get_analysis(1, email_id, attachment_id)
        self.assertEqual(result["fields"]["BL_NUMBER"], "")
        self.assertEqual(result["suggested_fields"]["BL_NUMBER"], "BL-100")
        with self.assertRaisesRegex(mail_attachments.AttachmentError, "missing_bl_number"):
            mail_attachments.associate(1, email_id, attachment_id, 1)
        result["fields"]["BL_NUMBER"] = result["suggested_fields"]["BL_NUMBER"]
        mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], None)
        self.assertEqual(mail_attachments.get_analysis(1, email_id, attachment_id)["suggested_fields"], {})
        mail_attachments.associate(1, email_id, attachment_id, 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 1)

    def test_edited_manifest_totals_and_validation(self):
        email_id, attachment_id = self.save("manifest.xlsx")
        analysis = self.analysis("BL-MISSING", "warehouse_manifest")
        analysis["warehouse_receipt"] = {
            "bl_number": "BL-MISSING", "weight_unit": "KG", "total_net_weight": "900",
            "containers": [{"container_number": "A1", "net_weight": "20"}],
        }
        self.process(attachment_id, analysis)
        result = mail_attachments.get_analysis(1, email_id, attachment_id)
        result["fields"]["BL_NUMBER"] = "BL-100"
        def row(number, net):
            return dict(zip(mail_attachments.CONTAINER_FIELDS, (number, "", "", net, "2", "-1", "")))
        receipt = {"weight_unit": "KG", "weighing_place": "Port", "containers": [row("A1", "12.5"), row("B2", "7")]}
        duplicate = {**receipt, "containers": [row("A1", "1"), row("a1", "2")]}
        with self.assertRaises(ValueError):
            mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], duplicate)
        invalid = {**receipt, "containers": [row("A1", "-1")]}
        with self.assertRaises(ValueError):
            mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], invalid)
        missing_net = {**receipt, "containers": [row("A1", "")]}
        with self.assertRaises(ValueError):
            mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], missing_net)
        mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], receipt)
        mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100")
        stored = json.loads(self.scalar("SELECT WAREHOUSE_RECEIPT_JSON FROM waybills WHERE BL_NUMBER='BL-100'"))
        self.assertEqual(stored["total_net_weight"], "19.5")
        self.assertEqual(stored["total_package_count"], "4")
        self.assertEqual(stored["package_variance"], "-2")
        self.assertIsNone(stored["total_gross_weight"])
        self.assertEqual(stored["bl_number"], "BL-100")

    def test_edited_bill_creates_order_using_corrected_values(self):
        email_id, attachment_id = self.save()
        self.process(attachment_id, self.analysis(""))
        result = mail_attachments.get_analysis(1, email_id, attachment_id)
        result["fields"].update(BL_NUMBER="BL-EDITED", BL_NET_WEIGHT="12345")
        mail_attachments.save_analysis(1, email_id, attachment_id, result["revision"], result["fields"], None)
        config = excel_analysis.COTTON_QUOTATION_SHEETS[0]
        quotation = {column: None for column, _header, _kind in config["columns"]}
        quotation.update(quotation_date="2026-12-12", source_filename=None, source_sheet_name=None)
        order_id = db_manager.create_order(
            1, "cotton", 1, None, None, quotation, "manual", "2026-12-30",
            "{}", "{}", 10, 1000, "CIF", "BAGS", mail_attachment_id=attachment_id,
        )
        self.assertEqual(self.scalar("SELECT BL_NET_WEIGHT FROM waybills WHERE order_id=?", (order_id,)), "12345")
        self.assertEqual(self.scalar("SELECT BL_NUMBER FROM waybills WHERE order_id=?", (order_id,)), "BL-EDITED")

    def test_image_dispatch_and_failed_analysis_can_be_retried(self):
        email_id, attachment_id = self.save("scan.png")
        with patch.object(mail_attachments.image_analysis, "analyze_image_shipping_document",
                          side_effect=RuntimeError("OCR unavailable")), self.assertLogs(mail_attachments.LOGGER, level="ERROR"):
            mail_attachments.process_one(self.database, attachment_id)
        self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["status"], "failed")
        mail_attachments.retry(1, email_id, attachment_id)
        with patch.object(mail_attachments.image_analysis, "analyze_image_shipping_document",
                          return_value=self.analysis(category="phytosanitary_certificate")) as analyzer:
            mail_attachments.process_one(self.database, attachment_id)
        analyzer.assert_called_once()
        self.assertEqual(self.scalar("SELECT category FROM order_related_documents"), "phytosanitary_certificate")

    def test_manifest_lock_rolls_back_document_and_preserves_receipt(self):
        old = {"bl_number": "BL-100", "containers": [], "total_net_weight": "10"}
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute("UPDATE waybills SET WAREHOUSE_RECEIPT_JSON = ? WHERE BL_NUMBER='BL-100'", (json.dumps(old),))
            c.execute(
                """INSERT INTO goods_transfers (document_id, order_id, user_id, sale_id,
                   BL_NUMBER, net_weight_kg) VALUES (10, 1, 1, 1, 'BL-100', '10')"""
            )
        email_id, attachment_id = self.save("manifest.xlsx")
        analysis = self.analysis(category="warehouse_manifest")
        analysis["warehouse_receipt"] = {**old, "total_net_weight": "20"}
        with self.assertLogs(mail_attachments.LOGGER, level="ERROR"):
            self.process(attachment_id, analysis)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        self.assertEqual(json.loads(self.scalar("SELECT WAREHOUSE_RECEIPT_JSON FROM waybills WHERE BL_NUMBER='BL-100'")), old)
        self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["error"], "warehouse_transfer_locked")
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)

    def test_new_order_and_link_are_atomic_and_retries_reuse_order(self):
        _, attachment_id = self.save()
        self.process(attachment_id, self.analysis("BL-NEW"))
        config = excel_analysis.COTTON_QUOTATION_SHEETS[0]
        quotation = {column: None for column, _header, _kind in config["columns"]}
        quotation.update(quotation_date="2026-12-12", source_filename=None, source_sheet_name=None)

        def create():
            return db_manager.create_order(
                1, "cotton", 1, None, None, dict(quotation), "manual", "2026-12-30",
                "{}", "{}", 10, 1000, "CIF", "BAGS", mail_attachment_id=attachment_id,
            )

        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute(
                """CREATE TRIGGER reject_mail_link BEFORE INSERT ON waybill_documents
                   BEGIN SELECT RAISE(ABORT, 'link failed'); END"""
            )
        before = self.scalar("SELECT count(*) FROM cotton_quotation_summary")
        with self.assertRaises(sqlite3.IntegrityError):
            create()
        self.assertEqual(self.scalar("SELECT count(*) FROM orders"), 2)
        self.assertEqual(self.scalar("SELECT count(*) FROM cotton_quotation_summary"), before)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute("DROP TRIGGER reject_mail_link")
        order_id = create()
        self.assertEqual(create(), order_id)
        self.assertEqual(self.scalar("SELECT count(*) FROM orders"), 3)
        self.assertEqual(self.scalar("SELECT order_id FROM waybills WHERE BL_NUMBER='BL-NEW'"), order_id)

    def test_new_order_rolls_back_if_recognized_bill_belongs_to_another_order(self):
        _, attachment_id = self.save()
        self.process(attachment_id, self.analysis("BL-OTHER"))
        config = excel_analysis.COTTON_QUOTATION_SHEETS[0]
        quotation = {column: None for column, _header, _kind in config["columns"]}
        quotation.update(quotation_date="2026-12-12", source_filename=None, source_sheet_name=None)
        before = self.scalar("SELECT count(*) FROM cotton_quotation_summary")
        with self.assertRaises(mail_attachments.AttachmentError) as error:
            db_manager.create_order(
                1, "cotton", 1, None, None, quotation, "manual", "2026-12-30",
                "{}", "{}", 10, 1000, "CIF", "BAGS", mail_attachment_id=attachment_id,
            )
        self.assertEqual(str(error.exception), "bl_number_conflict")
        self.assertEqual(self.scalar("SELECT count(*) FROM orders"), 2)
        self.assertEqual(self.scalar("SELECT count(*) FROM cotton_quotation_summary"), before)
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)

    def test_all_supported_quotation_templates_import_once_with_ownership(self):
        workbook = Workbook()
        workbook.remove(workbook.active)
        for config in excel_analysis.QUOTATION_SHEETS:
            sheet = workbook.create_sheet(config["worksheet"])
            sheet.append([header for _column, header, _kind in config["columns"]])
            sheet.append([
                f"batch-{config['key']}" if column == "batch_number"
                else config["product"] if column == "product"
                else 10 if kind != "TEXT" else "test"
                for column, _header, kind in config["columns"]
            ])
        output = BytesIO()
        workbook.save(output)
        email_id, attachment_id = self.save("quotations.xlsx", output.getvalue())
        mail_attachments.process_one(self.database, attachment_id)
        mail_attachments.process_one(self.database, attachment_id)
        item = mail_manager.get_email(1, email_id)["attachments"][0]
        self.assertEqual(item["status"], "imported")
        for config in excel_analysis.QUOTATION_SHEETS:
            self.assertEqual(self.scalar(
                f"SELECT count(*) FROM {config['table']} WHERE source_upload_id = ? AND owner_user_id = 1",
                (item["upload_id"],),
            ), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM uploads"), 1)
        self.assertIsNone(db_manager.get_upload_content(item["upload_id"], 2))
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.retry(1, email_id, attachment_id)

    def test_unknown_workbook_remains_unrecognized_without_import(self):
        workbook = Workbook()
        workbook.active.append(["arbitrary", "columns"])
        workbook.active.append(["data", "data"])
        output = BytesIO()
        workbook.save(output)
        email_id, attachment_id = self.save("unknown.xlsx", output.getvalue())
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "unknown"},
        ):
            mail_attachments.process_one(self.database, attachment_id)
        self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["status"], "unrecognized")
        self.assertEqual(self.scalar("SELECT count(*) FROM uploads"), 0)

    def test_real_manifest_updates_receipt_without_overwriting_bill_weight(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["提单号", "BL-100"])
        sheet.append(["集装箱号", "毛重(KG)", "皮重(KG)", "净重(KG)", "包数"])
        sheet.append(["TEMU0000001", 20010, 10, 20000, 1000])
        output = BytesIO()
        workbook.save(output)
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute("UPDATE waybills SET BL_NET_WEIGHT='19000' WHERE BL_NUMBER='BL-100'")
        email_id, attachment_id = self.save("manifest.xlsx", output.getvalue())
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "warehouse_manifest"},
        ):
            mail_attachments.process_one(self.database, attachment_id)
        item = mail_manager.get_email(1, email_id)["attachments"][0]
        self.assertEqual((item["status"], item["category"]), ("linked", "warehouse_manifest"))
        receipt = json.loads(self.scalar("SELECT WAREHOUSE_RECEIPT_JSON FROM waybills WHERE BL_NUMBER='BL-100'"))
        self.assertEqual(str(receipt["total_net_weight"]), "20000")
        self.assertEqual(self.scalar("SELECT BL_NET_WEIGHT FROM waybills WHERE BL_NUMBER='BL-100'"), "19000")

    def test_failed_quotation_import_rolls_back_all_sheets_and_upload(self):
        config = excel_analysis.QUOTATION_SHEETS[0]
        values = {column: None for column, _header, _kind in config["columns"]}
        values.update(batch_number="batch", net_weight_tons=10)
        email_id, attachment_id = self.save("invalid.xlsx")
        before = self.scalar("SELECT count(*) FROM cotton_quotation_summary")
        sesame = excel_analysis.QUOTATION_SHEETS[1]
        sesame_values = {column: None for column, _header, _kind in sesame["columns"]}
        sesame_values["batch_number"] = "sesame"
        matches = [(config, "COTTON", [(2, values)]), (sesame, "SESAME", [(2, sesame_values)])]
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute(
                """CREATE TRIGGER reject_sesame BEFORE INSERT ON sesame_quotation_summary
                   BEGIN SELECT RAISE(ABORT, 'quotation failed'); END"""
            )
        with patch.object(mail_attachments, "analyze", return_value=({"category": "quotation"}, matches)), \
                self.assertLogs(mail_attachments.LOGGER, level="ERROR"):
            mail_attachments.process_one(self.database, attachment_id)
        self.assertEqual(self.scalar("SELECT count(*) FROM cotton_quotation_summary"), before)
        self.assertEqual(self.scalar("SELECT count(*) FROM uploads"), 0)
        self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["status"], "failed")

    def test_pending_batch_continues_after_failure_and_rechecks_unmatched_without_ocr(self):
        _, bad_id = self.save(uid="1")
        _, unmatched_id = self.save(uid="2")
        with patch.object(mail_attachments, "analyze",
                          side_effect=[RuntimeError("bad file"), (self.analysis("BL-LATER"), [])]), \
                self.assertLogs(mail_attachments.LOGGER, level="ERROR"):
            mail_attachments.process_pending(self.database)
        self.assertEqual(self.scalar("SELECT processing_status FROM received_email_attachments WHERE id=?", (bad_id,)), "failed")
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute("INSERT INTO waybills (BL_NUMBER, order_id) VALUES ('BL-LATER', 1)")
        with patch.object(mail_attachments, "analyze") as analyze:
            mail_attachments.process_pending(self.database)
        analyze.assert_not_called()
        self.assertEqual(self.scalar("SELECT processing_status FROM received_email_attachments WHERE id=?", (unmatched_id,)), "linked")

    def test_binding_changes_do_not_transfer_attachment_ownership(self):
        email_id, attachment_id = self.save()
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute("UPDATE users SET mail_address = 'new@example.com' WHERE id = 1")
            c.execute("UPDATE users SET mail_address = 'one@example.com' WHERE id = 2")
        with patch.object(mail_attachments, "analyze") as analyze:
            mail_attachments.process_one(self.database, attachment_id)
        analyze.assert_not_called()
        self.assertEqual(mail_manager.get_email(2, email_id)["attachments"], [])
        self.assertIsNone(mail_manager.get_attachment(2, email_id, attachment_id))
        with self.assertRaises(mail_attachments.AttachmentError):
            mail_attachments.retry(2, email_id, attachment_id)

    def test_attachment_without_extension_uses_declared_image_type(self):
        with patch.object(mail_attachments.image_analysis, "analyze_image_shipping_document",
                          return_value=self.analysis()) as analyzer:
            analysis, matches = mail_attachments.analyze("attachment", b"image", "image/png")
        analyzer.assert_called_once_with("attachment.png", b"image", "zh-CN")
        self.assertEqual(analysis["category"], "bill_of_lading")
        self.assertEqual(matches, [])

    def test_legacy_or_rotated_keys_block_all_processing_entry_points(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                with closing(sqlite3.connect(self.database)) as c, c:
                    c.execute("UPDATE users SET mail_read_key=? WHERE id=1", (self.read_key,))
                email_id, attachment_id = self.save()
                self.process(attachment_id, self.analysis("BL-MISSING"))
                with closing(sqlite3.connect(self.database)) as c, c:
                    if legacy:
                        c.execute("UPDATE received_emails SET attachment_key_verified=0 WHERE id=?", (email_id,))
                    else:
                        c.execute("UPDATE users SET mail_read_key='replacement-key' WHERE id=1")
                with patch.object(mail_attachments, "analyze") as analyze:
                    mail_attachments.process_one(self.database, attachment_id)
                analyze.assert_not_called()
                for action in (
                    lambda: mail_attachments.retry(1, email_id, attachment_id),
                    lambda: mail_attachments.associate(1, email_id, attachment_id, 1, "BL-100"),
                ):
                    with self.assertRaises(mail_attachments.AttachmentError) as error:
                        action()
                    self.assertEqual(str(error.exception), "mail_key_required")
                with closing(sqlite3.connect(self.database)) as c, c:
                    with self.assertRaises(mail_attachments.AttachmentError):
                        mail_attachments.link_in_transaction(c, 1, attachment_id, 1, new_order=True)
                self.assertEqual(mail_manager.get_email(1, email_id)["attachments"][0]["status"], "blocked")
        self.assertEqual(self.scalar("SELECT count(*) FROM order_related_documents"), 0)

    def test_legacy_attachment_migration_assigns_owner_only_once(self):
        with closing(sqlite3.connect(":memory:")) as c, c:
            c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, mail_address TEXT, mail_address_verified INTEGER)")
            c.execute("INSERT INTO users VALUES (1, 'one@example.com', 1)")
            db_manager.initialize_mail_tables(c)
            c.execute("DROP TABLE received_email_attachments")
            c.execute(
                """CREATE TABLE received_email_attachments (
                   id INTEGER PRIMARY KEY, email_id INTEGER, filename TEXT, content_type TEXT, content BLOB)"""
            )
            c.execute(
                """INSERT INTO received_emails (id, mailbox, uid_validity, uid, sender,
                   sender_address, subject, sent_at) VALUES (1, 'inbox', '1', '1',
                   'one@example.com', 'one@example.com', '', '')"""
            )
            c.execute("INSERT INTO received_email_attachments (id, email_id, filename, content_type, content) VALUES (1, 1, 'a.pdf', 'application/pdf', X'01')")
            db_manager.initialize_mail_tables(c)
            self.assertEqual(c.execute("SELECT owner_user_id FROM received_email_attachments").fetchone()[0], 1)
            c.execute("UPDATE users SET mail_address = 'changed@example.com' WHERE id = 1")
            db_manager.initialize_mail_tables(c)
            self.assertEqual(c.execute("SELECT owner_user_id FROM received_email_attachments").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
