from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import parse_qs, quote, unquote, urlsplit

from business_managers import account_manager
import docs_analysis.ai_analysis as ai_analysis
import auth_manager
import db_manager
import docs_analysis.image_analysis as image_analysis
import business_managers.contract_maker.import_invoice as import_invoice
import business_managers.contract_maker.import_packinglist as import_packinglist
import business_managers.contract_maker.domestic_sale_contract as domestic_sale_contract
from business_managers import order_manager
from business_managers import order_progress
from business_managers import goods_transfer
import local_environment
from business_managers import mail_manager
from business_managers import mail_attachments
import mail_server.mail_server as mail_server
from business_managers import outcall_api
import docs_analysis.pdf_analysis as pdf_analysis
import business_managers.contract_maker.purchase_contract as purchase_contract
from business_managers import quotation_manager
from business_managers import products_pricing
from business_managers import sale_manager
from business_managers import sale_invoice
from business_managers import receipt_manager
from docs_analysis.ai_analysis import TEXT_EXTENSIONS, decode_text_file
from docs_analysis.excel_analysis import EXCEL_EXTENSIONS, ExcelAnalysisError, build_excel_analysis
from i18n import SUPPORTED_LOCALES, get_locale, get_messages, translate
from docs_analysis.image_analysis import (
    IMAGE_MIME_TYPES,
    is_image_file,
)
from docs_analysis.pdf_analysis import (
    PDF_EXTENSIONS,
    PdfAnalysisError,
    build_pdf_analysis,
)
from workflows.document_graph import run_document_workflow


LOCAL_ENV_PATH = Path(__file__).with_name(".env")


def load_local_environment():
    local_environment.load_local_environment(LOCAL_ENV_PATH)


load_local_environment()
ai_analysis.load_ai_configuration()


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024
SERVER_HOST = os.environ.get("HOST", "127.0.0.1")
SERVER_PORT = int(os.environ.get("PORT", "8000"))
CORS_ORIGINS = {
    origin.strip()
    for origin in os.environ.get(
        "CORS_ORIGINS",
        "http://127.0.0.1:5500,http://localhost:5500",
    ).split(",")
    if origin.strip()
}
ANALYZING_RELATED_DOCUMENTS = set()
ANALYZING_RELATED_DOCUMENTS_LOCK = threading.Lock()
RELATED_DOCUMENT_ANALYSIS_SLOTS = threading.BoundedSemaphore(2)
ANALYZING_RECEIPTS = set()
DOCUMENT_BELONGING = {"payment", "receipt"}


def analyze_sale_receipt_upload(user_id, upload_id):
    upload = None
    try:
        upload = db_manager.get_sale_receipt_upload(upload_id, user_id)
        if upload is None:
            return
        analysis = receipt_manager.analyze_receipt(
            upload["source_filename"], upload["content"]
        )
        db_manager.complete_sale_receipt_analysis(upload_id, user_id, analysis)
    except Exception:
        logging.exception("Could not analyze sale receipt upload %s", upload_id)
        if upload is not None:
            db_manager.discard_financial_upload("receipts", user_id, upload["sale_id"], upload_id)
    finally:
        with ANALYZING_RELATED_DOCUMENTS_LOCK:
            ANALYZING_RECEIPTS.discard(upload_id)


def analyze_order_payment_upload(user_id, upload_id):
    upload = None
    try:
        upload = db_manager.get_order_payment_upload(upload_id, user_id)
        if upload is None:
            return
        analysis = receipt_manager.analyze_receipt(
            upload["source_filename"], upload["content"]
        )
        db_manager.complete_order_payment_analysis(upload_id, user_id, analysis)
    except Exception:
        logging.exception("Could not analyze order payment upload %s", upload_id)
        if upload is not None:
            db_manager.discard_financial_upload("payments", user_id, upload["order_id"], upload_id)


def analyze_related_document(user_id, order_id, document_id, locale):
    failed = False
    try:
        with RELATED_DOCUMENT_ANALYSIS_SLOTS:
            stored = db_manager.get_order_related_document_bytes(
                user_id, order_id, document_id
            )
            if stored is None:
                return
            filename, _content_type, content, previous_category = stored
            extension = Path(filename).suffix.lower()
            if extension in EXCEL_EXTENSIONS:
                analysis = build_excel_analysis(content, locale)
            else:
                result = run_document_workflow(
                    {
                        "filename": filename, "content": content, "locale": locale,
                        "expected_category": previous_category,
                    },
                    thread_id=f"order-document-{user_id}-{order_id}-{document_id}",
                )
                analysis = result["analysis"]
            if previous_category == "certificate_of_origin" and analysis["category"] != previous_category:
                analysis.update({
                    "category": previous_category, "category_label": previous_category,
                    "fields": {}, "waybill": None, "matched": True,
                })
                if "status" in analysis:
                    analysis["status"] = "recognized"
                analysis = pdf_analysis.enrich_origin_certificate(
                    analysis, image_analysis.extract_coo_document(content, extension)
                )
            db_manager.update_order_related_analysis(document_id, user_id, order_id, analysis)
    except Exception:
        failed = True
        logging.exception("Could not analyze related document %s", document_id)
    finally:
        with ANALYZING_RELATED_DOCUMENTS_LOCK:
            if failed:
                try:
                    db_manager.fail_order_related_analysis(document_id, user_id, order_id)
                except db_manager.DatabaseError:
                    logging.exception("Could not record analysis failure for document %s", document_id)
            ANALYZING_RELATED_DOCUMENTS.discard(document_id)


def resume_pending_document_analysis(documents, locale):
    for user_id, order_id, document_id in documents:
        with ANALYZING_RELATED_DOCUMENTS_LOCK:
            if document_id in ANALYZING_RELATED_DOCUMENTS:
                continue
            ANALYZING_RELATED_DOCUMENTS.add(document_id)
        analyze_related_document(user_id, order_id, document_id, locale)


def build_preview(filename, upload_id, file_bytes, locale):
    extension = Path(filename).suffix.lower()
    if extension in PDF_EXTENSIONS:
        return {"type": "pdf", "url": f"/api/uploads/{upload_id}/content"}
    if is_image_file(filename):
        return image_analysis.build_image_preview(upload_id)
    if extension not in TEXT_EXTENSIONS:
        return {"type": "unsupported", "message": translate(locale, "preview.unsupported")}

    text = decode_text_file(file_bytes)
    if text is None:
        return {"type": "invalid_encoding", "message": translate(locale, "preview.invalid_encoding")}
    return {"type": "text", "text": text}


def build_analysis(filename, file_bytes, locale):
    extension = Path(filename).suffix.lower()
    if is_image_file(filename):
        return image_analysis.build_image_analysis(locale)
    if extension == ".pdf":
        try:
            return build_pdf_analysis(file_bytes, locale)
        except PdfAnalysisError as error:
            logging.warning("PDF analysis failed for %s: %s", filename, error)
            return {
                "type": "error",
                "message": translate(locale, "analysis.cannot_analyze", error=str(error)),
            }
    if extension in EXCEL_EXTENSIONS:
        try:
            return build_excel_analysis(file_bytes, locale)
        except ExcelAnalysisError as error:
            logging.warning("Excel analysis failed for %s: %s", filename, error)
            return {
                "type": "error",
                "message": translate(locale, "analysis.cannot_analyze", error=str(error)),
            }
    if extension not in TEXT_EXTENSIONS:
        return {"type": "unsupported", "message": translate(locale, "analysis.unsupported")}

    text = decode_text_file(file_bytes)
    if text is None:
        return {
            "type": "error",
            "message": translate(locale, "analysis.invalid_encoding"),
        }
    return {
        "type": "text",
        "line_count": len(text.splitlines()),
        "character_count": len(text),
        "word_count": len(text.split()),
    }


class ApiHandler(BaseHTTPRequestHandler):
    def _locale(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            language_cookie = None
        else:
            language_cookie = cookies.get("language")
        requested = parse_qs(urlsplit(self.path).query).get("locale", [None])[0]
        preferred = requested or (language_cookie.value if language_cookie else None)
        return get_locale(self.headers.get("Accept-Language", ""), preferred)

    def _t(self, key, **values):
        return translate(self._locale(), key, **values)

    def _add_cors_headers(self):
        origin = self.headers.get("Origin")
        if origin in CORS_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _send_json(self, data, status_code=200, cookie=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self._add_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status_code, code, message):
        self._send_json(
            {"error": {"code": code, "message": message}},
            status_code,
        )

    def _send_file(self, body, content_type, filename):
        self.send_response(200)
        self._add_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self._send_error_json(
            code,
            "http_error",
            message or self.responses.get(code, ("Request failed",))[0],
        )

    def _read_json(self, array_fields=(), object_fields=(), max_bytes=MAX_JSON_BYTES):
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json(400, "invalid_length", self._t("request.invalid_length"))
            return None
        if content_length <= 0 or content_length > max_bytes:
            self._send_error_json(400, "invalid_size", self._t("request.invalid_form_size"))
            return None
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            self._send_error_json(400, "invalid_content_type", self._t("request.invalid_form_type"))
            return None
        try:
            fields = json.loads(self.rfile.read(content_length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(400, "invalid_json", self._t("request.invalid_form_content"))
            return None
        if not isinstance(fields, dict) or any(
            not isinstance(value, str) and not (
                key in array_fields and isinstance(value, list) and all(
                    isinstance(item, dict)
                    and all(isinstance(item_value, str) for item_value in item.values())
                    for item in value
                )
            ) and not (key in object_fields and isinstance(value, dict))
            for key, value in fields.items()
        ):
            self._send_error_json(400, "invalid_fields", self._t("request.invalid_form_content"))
            return None
        return fields

    def _require_user(self):
        try:
            user = auth_manager.get_current_user(self.headers.get("Cookie", ""))
        except db_manager.DatabaseError:
            logging.exception("Could not read the current session")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return None
        if user is None:
            self._send_error_json(401, "unauthorized", self._t("auth.login_required"))
            return None
        return user

    def _handle_auth(self):
        fields = self._read_json()
        if fields is None:
            return
        try:
            body, status_code, cookie = auth_manager.authenticate(fields)
        except auth_manager.AuthError as error:
            self._send_error_json(
                error.status,
                error.code,
                self._t(error.message_key),
            )
            return
        except db_manager.DatabaseError:
            logging.exception("Authentication database operation failed")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        self._send_json(body, status_code, cookie)

    def _handle_logout(self):
        try:
            cookie = auth_manager.logout(self.headers.get("Cookie", ""))
        except db_manager.DatabaseError:
            logging.exception("Could not delete the session")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        self._send_json(
            {"ok": True},
            cookie=cookie,
        )

    def _handle_market_prices(self):
        try:
            result = outcall_api.get_market_prices()
        except outcall_api.MarketDataUnavailable:
            self._send_error_json(
                502,
                "market_data_unavailable",
                self._t("market.unavailable"),
            )
            return
        self._send_json(result)

    def _handle_sudan_cotton_pricing(self):
        fields = self._read_json()
        if fields is None:
            return
        try:
            result = products_pricing.calculate_sudan_cotton_pricing(fields)
        except products_pricing.PricingInputError:
            self._send_error_json(
                400,
                "invalid_pricing_input",
                self._t("market.sudan_pricing_invalid_input"),
            )
            return
        self._send_json(result)

    def _handle_product_purchase_pricing(self):
        fields = self._read_json()
        if fields is None:
            return
        try:
            result = products_pricing.calculate_product_purchase_pricing(fields)
        except products_pricing.PricingInputError:
            self._send_error_json(
                400,
                "invalid_product_pricing_input",
                self._t("market.product_pricing_invalid_input"),
            )
            return
        self._send_json(result)

    def _handle_cotton_quotations(self, user_id):
        try:
            sheets = db_manager.get_cotton_quotations(user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read cotton quotations")
            self._send_error_json(
                500,
                "database_error",
                self._t("request.database_read_error"),
            )
            return
        self._send_json({"sheets": sheets})

    def _handle_update_cotton_quotation(self, row_number, user_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            values = quotation_manager.validate_fields(fields)
        except (ValueError, OverflowError):
            self._send_error_json(400, "invalid_quotation", self._t("quotation.invalid"))
            return
        try:
            updated = db_manager.update_cotton_quotation(row_number, user_id, values)
        except db_manager.DatabaseError:
            logging.exception("Could not update cotton quotation")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if not updated:
            self._send_error_json(404, "quotation_not_found", self._t("quotation.not_editable"))
            return
        self._send_json({"ok": True})

    def _handle_create_order(self, user_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            order_id = order_manager.create_order(user_id, fields)
        except db_manager.QuotationAlreadyOrdered:
            self._send_error_json(409, "quotation_already_ordered", self._t("order.already_ordered"))
            return
        except mail_attachments.AttachmentError as error:
            self._send_error_json(
                404 if str(error) == "not_found" else 409, str(error),
                self._t({
                    "mail_key_required": "mail.key_required",
                    "bl_number_conflict": "mail.bl_number_conflict",
                    "missing_bl_number": "mail.missing_bl_number",
                    "bl_number_mismatch": "mail.bl_number_mismatch",
                }.get(str(error), "mail.process_failed")),
            )
            return
        except (ValueError, OverflowError):
            self._send_error_json(400, "invalid_order", self._t("order.invalid"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not save order")
            self._send_error_json(500, "database_error", self._t("order.save_failed"))
            return
        self._send_json({"order": {"id": order_id}}, 201)

    def _handle_list_suppliers(self, user_id):
        try:
            suppliers = db_manager.list_suppliers(user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not list suppliers")
            self._send_error_json(
                500, "database_error", self._t("request.database_read_error")
            )
            return
        self._send_json({"suppliers": suppliers})

    def _handle_create_supplier(self, user_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            supplier = db_manager.create_supplier(user_id, fields)
        except ValueError:
            self._send_error_json(
                400, "invalid_supplier", self._t("supplier.invalid")
            )
            return
        except db_manager.DatabaseError:
            logging.exception("Could not create supplier")
            self._send_error_json(
                500, "database_error", self._t("supplier.save_failed")
            )
            return
        self._send_json({"supplier": supplier}, 201)

    def _handle_update_supplier(self, user_id, supplier_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            supplier = db_manager.update_supplier(user_id, supplier_id, fields)
        except ValueError:
            self._send_error_json(400, "supplier_invalid", self._t("supplier.invalid"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not update supplier %s", supplier_id)
            self._send_error_json(500, "supplier_save_failed", self._t("supplier.save_failed"))
            return
        if supplier is None:
            self._send_error_json(404, "supplier_not_found", self._t("supplier.required"))
            return
        self._send_json({"supplier": supplier})

    def _handle_list_orders(self, user_id, order_id=None):
        try:
            orders = db_manager.list_orders(user_id, order_id)
            progress = (
                order_progress.get_order_progress(user_id, order_id)
                if order_id is not None and orders else None
            )
            sale_manager.add_order_sales_profits(user_id, orders)
            if order_id is None:
                for order in orders:
                    order["progress"] = order_progress.get_order_progress(user_id, order["id"])
                    if order["progress"] is None:
                        raise db_manager.DatabaseError("Order disappeared while reading progress")
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not read orders")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if order_id is not None:
            if not orders:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            if progress is None:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            self._send_json({"order": orders[0], "progress": progress})
        else:
            self._send_json({"orders": orders})

    def _handle_list_waybills(self, user_id):
        try:
            waybills = db_manager.list_waybills(user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read waybills")
            self._send_error_json(
                500, "database_error", self._t("request.database_read_error")
            )
            return
        self._send_json({"waybills": waybills})

    def _handle_update_order(self, user_id, order_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            updated = order_manager.update_order(user_id, order_id, fields)
        except (ValueError, OverflowError):
            self._send_error_json(400, "invalid_order", self._t("order.invalid"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not update order")
            self._send_error_json(500, "database_error", self._t("order.save_failed"))
            return
        if not updated["updated"]:
            self._send_error_json(404, "order_not_found", self._t("order.not_found"))
            return
        self._send_json({
            "ok": True,
            "purchase_contract_deleted": bool(
                updated["purchase_contract_deleted"]
            ),
        })

    def _handle_update_sales_profit_inputs(self, user_id, order_id):
        fields = self._read_json()
        if fields is None:
            return
        try:
            updated = sale_manager.save_sales_profit_inputs(user_id, order_id, fields)
        except ValueError:
            self._send_error_json(400, "invalid_sales_profit_inputs", self._t("order.sales_profit_inputs_invalid"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not update sales profit inputs for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("order.save_failed"))
            return
        if not updated:
            self._send_error_json(404, "order_not_found", self._t("order.not_found"))
            return
        self._send_json({"ok": True})

    def _handle_delete_order(self, user_id, order_id):
        try:
            deleted = db_manager.delete_order(user_id, order_id)
        except db_manager.DatabaseError:
            logging.exception("Could not delete order")
            self._send_error_json(500, "database_error", self._t("request.delete_failed"))
            return
        if not deleted:
            self._send_error_json(404, "order_not_found", self._t("order.not_found"))
            return
        self._send_json({"ok": True})

    def _handle_user_profile(self, user_id):
        try:
            profile = db_manager.get_user_profile(user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read user profile %s", user_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_read_error")
            )
            return
        if profile is None:
            self._send_error_json(404, "user_not_found", self._t("profile.not_found"))
            return
        self._send_json({"profile": profile})

    def _handle_company_profiles(self, user_id, profile_id=None):
        if self.command == "GET":
            try:
                profiles = sale_manager.list_profiles(user_id)
            except db_manager.DatabaseError:
                logging.exception("Could not read company profiles")
                self._send_error_json(500, "database_error", self._t("request.database_read_error"))
                return
            self._send_json({"profiles": profiles})
            return
        fields = self._read_json()
        if fields is None:
            return
        try:
            saved_id = sale_manager.save_profile(user_id, fields, profile_id)
        except ValueError:
            self._send_error_json(400, "invalid_profile", self._t("sale.profile_invalid"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not save company profile")
            self._send_error_json(500, "database_error", self._t("profile.save_failed"))
            return
        if saved_id is None:
            self._send_error_json(404, "profile_not_found", self._t("profile.not_found"))
            return
        self._send_json({"id": saved_id}, 201 if profile_id is None else 200)

    def _handle_sales(self, user_id, order_id=None, sale_id=None):
        fields = None if self.command in ("GET", "DELETE") else self._read_json(
            array_fields=("waybills",)
        )
        if self.command not in ("GET", "DELETE") and fields is None:
            return
        try:
            if self.command == "GET":
                self._send_json({"sales": sale_manager.list_sales(user_id, order_id)})
            elif self.command == "POST":
                sale_id = sale_manager.create_sale(user_id, order_id, fields)
                self._send_json({"sale": {"id": sale_id}}, 201)
            elif self.command == "PATCH":
                saved = sale_manager.save_sale(user_id, order_id, fields, sale_id)
                if saved is None:
                    self._send_error_json(404, "sale_not_found", self._t("sale.not_found"))
                else:
                    self._send_json({"sale": {"id": saved}})
            else:
                if not sale_manager.delete_sale(user_id, order_id, sale_id):
                    self._send_error_json(404, "sale_not_found", self._t("sale.not_found"))
                else:
                    self._send_json({"ok": True})
        except sale_manager.OrderNotFound:
            self._send_error_json(404, "order_not_found", self._t("order.not_found"))
        except sale_manager.SaleInventoryError:
            self._send_error_json(
                400, "insufficient_waybill_stock", self._t("sale.insufficient_stock")
            )
        except sale_manager.SaleDeliveredError:
            self._send_error_json(400, "sale_already_delivered", self._t("sale.delivered_edit_invalid"))
        except sale_manager.SaleAllocationError:
            self._send_error_json(400, "invalid_sale_waybills", self._t("sale.waybill_invalid"))
        except ValueError:
            self._send_error_json(400, "invalid_sale", self._t("sale.invalid"))
        except db_manager.DatabaseError:
            logging.exception("Could not process sales for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("sale.save_failed"))

    def _sale_receipts_match(self, path):
        match = re.fullmatch(
            r"/api/sales/([1-9][0-9]{0,18})/receipts(?:/[1-9][0-9]{0,18})?", path
        )
        if match is None or int(match.group(1)) >= 2 ** 63:
            return None
        return int(match.group(1))

    def _handle_sale_receipts(self, user_id, sale_id):
        try:
            if self.command == "GET":
                receipts = db_manager.list_sale_receipts(user_id, sale_id)
                if receipts is None:
                    self._send_error_json(404, "sale_not_found", self._t("sale.not_found"))
                else:
                    self._send_json(receipts)
                return
            if self.command == "PATCH":
                match = re.fullmatch(
                    r"/api/sales/[1-9][0-9]{0,18}/receipts/([1-9][0-9]{0,18})",
                    urlsplit(self.path).path,
                )
                fields = self._read_json()
                if fields is None or match is None:
                    return
                required = {"receipt_date", "amount", "currency", "payer", "payee"}
                if fields.keys() != required or not all(
                    isinstance(value, str) for value in fields.values()
                ):
                    self._send_error_json(400, "invalid_receipt", self._t("receipt.invalid"))
                    return
                try:
                    receipt = receipt_manager.validate_receipt_fields(fields)
                except receipt_manager.ReceiptAnalysisError as error:
                    self._send_error_json(422, "invalid_receipt", str(error))
                    return
                receipt_id = db_manager.confirm_sale_receipt(
                    user_id, sale_id, int(match.group(1)), receipt
                )
                if receipt_id is None:
                    self._send_error_json(404, "receipt_upload_not_found", self._t("receipt.not_found"))
                else:
                    self._send_json({"receipt": {"id": receipt_id, **receipt}})
                return
            uploaded = self._read_uploaded_file()
            if uploaded is None:
                return
            filename, content_type, content = uploaded
            extension = Path(filename).suffix.lower()
            if extension not in PDF_EXTENSIONS | set(IMAGE_MIME_TYPES):
                self._send_error_json(
                    415, "invalid_receipt_type", self._t("receipt.file_type")
                )
                return
            saved = db_manager.create_sale_receipt_upload(
                user_id, sale_id, filename, content_type, content
            )
            if saved is None:
                self._send_error_json(404, "sale_not_found", self._t("sale.not_found"))
                return
            with ANALYZING_RELATED_DOCUMENTS_LOCK:
                ANALYZING_RECEIPTS.add(saved["id"])
            threading.Thread(
                target=analyze_sale_receipt_upload,
                args=(user_id, saved["id"]),
                daemon=True,
            ).start()
            self._send_json({"upload": saved}, 202)
        except db_manager.DatabaseError:
            logging.exception("Could not process receipts for sale %s", sale_id)
            self._send_error_json(
                500, "database_error", self._t("receipt.save_failed")
            )

    def _order_payments_match(self, path):
        match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/payments(?:/[1-9][0-9]{0,18})?",
            path,
        )
        if match is None or int(match.group(1)) >= 2 ** 63:
            return None
        return int(match.group(1))

    def _handle_order_payments(self, user_id, order_id):
        try:
            if self.command == "GET":
                payments = db_manager.list_order_payments(user_id, order_id)
                if payments is None:
                    self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                else:
                    self._send_json(payments)
                return
            if self.command == "PATCH":
                match = re.fullmatch(
                    r"/api/orders/[1-9][0-9]{0,18}/payments/([1-9][0-9]{0,18})",
                    urlsplit(self.path).path,
                )
                fields = self._read_json()
                if fields is None or match is None:
                    return
                try:
                    orders = db_manager.list_orders(user_id, order_id)
                    if not orders:
                        self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                        return
                    exchange_rate = orders[0]["pricing_inputs"].get("fx_cny_per_usd")
                    payment = receipt_manager.validate_receipt_fields(
                        fields,
                        default_exchange_rate=exchange_rate,
                        include_exchange_rate=True,
                    )
                except (KeyError, receipt_manager.ReceiptAnalysisError):
                    self._send_error_json(422, "invalid_payment", self._t("payment.invalid"))
                    return
                payment_id = db_manager.confirm_order_payment(
                    user_id, order_id, int(match.group(1)), payment
                )
                if payment_id is None:
                    self._send_error_json(404, "payment_upload_not_found", self._t("payment.not_found"))
                else:
                    self._send_json({"payment": {"id": payment_id, **payment}})
                return
            uploaded = self._read_uploaded_file()
            if uploaded is None:
                return
            filename, content_type, content = uploaded
            if Path(filename).suffix.lower() not in PDF_EXTENSIONS | set(IMAGE_MIME_TYPES):
                self._send_error_json(415, "invalid_payment_type", self._t("payment.file_type"))
                return
            saved = db_manager.create_order_payment_upload(
                user_id, order_id, filename, content_type, content
            )
            if saved is None:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            threading.Thread(
                target=analyze_order_payment_upload,
                args=(user_id, saved["id"]),
                daemon=True,
            ).start()
            self._send_json({"upload": saved}, 202)
        except db_manager.DatabaseError:
            logging.exception("Could not process payments for order %s", order_id)
            self._send_error_json(
                500, "database_error", self._t("payment.save_failed")
            )

    def _handle_generate_sale_contract(self, user_id, order_id, sale_id):
        try:
            sales = sale_manager.list_sales(user_id, order_id)
            sale = next((item for item in sales if item["id"] == sale_id), None)
            if sale is None:
                self._send_error_json(404, "sale_not_found", self._t("sale.not_found"))
                return
            orders = db_manager.list_orders(user_id, order_id)
            if not orders:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            profile = next(
                (
                    item for item in sale_manager.list_profiles(user_id)
                    if str(item["id"]) == str(sale.get("seller_id"))
                ),
                {},
            )
            pdf = domestic_sale_contract.build_sale_contract_pdf(
                sale, orders[0], profile
            )
        except sale_manager.OrderNotFound:
            self._send_error_json(404, "order_not_found", self._t("order.not_found"))
            return
        except domestic_sale_contract.SaleContractGenerationError:
            logging.exception("Could not generate sales contract for sale %s", sale_id)
            self._send_error_json(500, "contract_failed", self._t("order.contract_failed"))
            return
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not read sales contract data for sale %s", sale_id)
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        self._send_file(
            pdf,
            "application/pdf",
            f"sales-contract-{sale_id}.pdf",
        )

    def _handle_update_user_profile(self, user_id):
        fields = self._read_json()
        if fields is None:
            return
        expected = {
            "company_name",
            "company_address",
            "foreign_bank_account",
            "cny_bank_account",
        }
        optional = {"company_name_zh", "company_address_zh", "mail_address"}
        if (
            not (expected <= fields.keys() or fields.keys() == {"mail_address"})
            or fields.keys() - expected - optional
            or any(len(value) > 2000 for value in fields.values())
        ):
            self._send_error_json(
                400, "invalid_profile", self._t("profile.invalid")
            )
            return
        values = {key: value.strip() or None for key, value in fields.items()}
        mail_address = values.get("mail_address")
        if mail_address:
            self._send_error_json(
                400, "mail_verification_required", self._t("mail.verification_required")
            )
            return
        try:
            updated = db_manager.update_user_profile(user_id, values)
        except (ValueError, db_manager.DatabaseError):
            logging.exception("Could not update user profile %s", user_id)
            self._send_error_json(
                500, "database_error", self._t("profile.save_failed")
            )
            return
        if not updated:
            self._send_error_json(404, "user_not_found", self._t("profile.not_found"))
            return
        self._send_json({"ok": True})

    def _handle_mail_verification(self, user_id, confirm):
        fields = self._read_json()
        if fields is None:
            return
        field = "code" if confirm else "mail_address"
        if fields.keys() != {field}:
            self._send_error_json(400, "invalid_mail_request", self._t("profile.invalid"))
            return
        try:
            if confirm:
                mail_manager.confirm_verification(user_id, fields[field])
            else:
                mail_manager.request_verification(user_id, fields[field])
        except mail_manager.MailError as error:
            self._send_error_json(error.status, error.code, self._t(error.message_key))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not process email verification")
            self._send_error_json(500, "database_error", self._t("profile.save_failed"))
            return
        self._send_json({"ok": True})

    def _handle_mail_key_view(self, user_id, reveal):
        fields = self._read_json()
        if fields is None:
            return
        if fields.keys() != ({"code"} if reveal else set()):
            self._send_error_json(400, "invalid_mail_request", self._t("profile.invalid"))
            return
        try:
            if reveal:
                key = mail_manager.confirm_key_view(user_id, fields["code"])
                self._send_json({"mail_read_key": key})
                return
            mail_manager.request_key_view(user_id)
        except mail_manager.MailError as error:
            self._send_error_json(error.status, error.code, self._t(error.message_key))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not verify mail reading key access")
            self._send_error_json(500, "database_error", self._t("profile.save_failed"))
            return
        self._send_json({"ok": True})
    
    def _handle_accounts(self, user_id):
        try:
            accounts = account_manager.list_accounts(user_id)
            self._send_json({"accounts": accounts})
        except account_manager.DatabaseError:
            logging.exception("Could not read accounts")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return

    def _handle_mail(self, user_id, email_id=None, attachment_id=None):
        try:
            if email_id is None:
                self._send_json({"emails": mail_manager.list_emails(user_id)})
                return
            if attachment_id is None:
                email = mail_manager.get_email(user_id, email_id)
                if email is not None:
                    self._send_json({"email": email})
                    return
            else:
                attachment = mail_manager.get_attachment(user_id, email_id, attachment_id)
                if attachment is not None:
                    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", attachment[0] or "").strip(".")[:120] or "attachment"
                    self._send_file(attachment[1], "application/octet-stream", filename)
                    return
        except db_manager.DatabaseError:
            logging.exception("Could not read email")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        self._send_error_json(404, "mail_not_found", self._t("mail.not_found"))

    def _handle_mail_analysis(self, user_id, email_id, attachment_id, save=False):
        fields = self._read_json(object_fields=("fields", "warehouse_receipt"), max_bytes=1024 * 1024) if save else None
        if save and fields is None:
            return
        try:
            if save:
                if set(fields) != {"revision", "fields", "warehouse_receipt"}:
                    raise ValueError("Invalid analysis fields")
                mail_attachments.save_analysis(
                    user_id, email_id, attachment_id, fields["revision"],
                    fields["fields"], fields["warehouse_receipt"] or None,
                )
                self._send_json({"ok": True})
            else:
                self._send_json({"analysis": mail_attachments.get_analysis(user_id, email_id, attachment_id)})
        except mail_attachments.AttachmentError as error:
            self._send_error_json(404 if str(error) == "not_found" else 409, str(error), self._t({
                "mail_key_required": "mail.key_required",
                "analysis_changed": "mail.analysis_changed",
                "analysis_unavailable": "mail.analysis_unavailable",
            }.get(str(error), "mail.process_failed")))
        except ValueError:
            self._send_error_json(400, "invalid_mail_analysis", self._t("mail.analysis_invalid"))
        except sqlite3.Error:
            logging.exception("Could not access email attachment analysis")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))

    def _handle_mail_attachment(self, user_id, email_id, attachment_id, action):
        fields = self._read_json()
        if fields is None:
            return
        try:
            if action == "retry":
                if fields:
                    raise ValueError("Invalid retry fields")
                mail_attachments.retry(user_id, email_id, attachment_id)
                threading.Thread(
                    target=mail_attachments.process_one,
                    args=(db_manager.DATABASE_PATH, attachment_id), daemon=True,
                ).start()
            else:
                if fields.keys() not in ({"order_id"}, {"order_id", "bl_number"}):
                    raise ValueError("Invalid association fields")
                order_id = fields["order_id"]
                number = fields.get("bl_number")
                if (not re.fullmatch(r"[1-9][0-9]{0,18}", order_id)
                        or int(order_id) >= 2 ** 63
                        or (number is not None and not number.strip())):
                    raise ValueError("Invalid association")
                mail_attachments.associate(
                    user_id, email_id, attachment_id, int(order_id),
                    number.strip() if number is not None else None,
                )
        except mail_attachments.AttachmentError as error:
            self._send_error_json(
                404 if str(error) == "not_found" else 409, str(error),
                self._t({
                    "mail_key_required": "mail.key_required",
                    "bl_number_conflict": "mail.bl_number_conflict",
                    "missing_bl_number": "mail.missing_bl_number",
                    "bl_number_mismatch": "mail.bl_number_mismatch",
                }.get(str(error), "mail.process_failed")),
            )
            return
        except (ValueError, OverflowError):
            self._send_error_json(400, "invalid_mail_request", self._t("mail.process_failed"))
            return
        except db_manager.DatabaseError:
            logging.exception("Could not update email attachment")
            self._send_error_json(500, "database_error", self._t("mail.process_failed"))
            return
        self._send_json({"ok": True})

    def _handle_change_password(self, user_id, username):
        fields = self._read_json()
        if fields is None:
            return
        try:
            auth_manager.change_password(user_id, username, fields)
        except auth_manager.AuthError as error:
            self._send_error_json(
                error.status, error.code, self._t(error.message_key)
            )
            return
        except db_manager.DatabaseError:
            logging.exception("Could not change password for user %s", user_id)
            self._send_error_json(
                500, "database_error", self._t("profile.password_save_failed")
            )
            return
        self._send_json({"ok": True})

    def _handle_list_order_documents(self, user_id, order_id):
        try:
            orders = db_manager.list_orders(user_id, order_id)
            if not orders:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            documents = db_manager.list_order_documents(user_id, order_id)
            related_documents = db_manager.list_order_related_documents(
                user_id, order_id
            )
            sales = sale_manager.list_sales(user_id, order_id)
            waybills = db_manager.list_waybills(user_id, order_id)
            transfers = db_manager.list_goods_transfers(user_id, order_id)
            invoices = db_manager.list_sale_invoices(user_id, order_id)
            self._queue_pending_document_analysis(
                user_id, order_id, related_documents, self._locale()
            )
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not read documents for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        self._send_json({
            "documents": documents,
            "related_documents": related_documents,
            "sales": sales,
            "waybills": waybills,
            "goods_transfers": transfers,
            "sale_invoices": invoices,
            "has_intermediary": bool(orders[0].get("intermediary_id")),
        })

    def _handle_generate_purchase_contract(self, user_id, username, order_id):
        try:
            orders = db_manager.list_orders(user_id, order_id)
            if not orders:
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
            existing_documents = {
                item["document_type"]
                for item in db_manager.list_order_documents(user_id, order_id)
            }
            contract_types = (
                ["supplier_intermediary_contract", "intermediary_user_contract"]
                if orders[0].get("intermediary_id")
                else ["purchase_contract"]
            )
            missing_types = [
                document_type
                for document_type in contract_types
                if document_type not in existing_documents
            ]
            if missing_types:
                profile = db_manager.get_user_profile(user_id)
                if profile is None:
                    self._send_error_json(
                        404, "user_not_found", self._t("profile.not_found")
                    )
                    return
                contract_order = {
                    **orders[0],
                    "package_unit": db_manager.get_latest_waybill_pack_unit(
                        user_id, order_id
                    ),
                }
                generated = []
                for document_type in missing_types:
                    party_role = (
                        "direct"
                        if document_type == "purchase_contract"
                        else document_type.removesuffix("_contract")
                    )
                    generated.append((
                        document_type,
                        f"{document_type.replace('_', '-')}-{order_id}.pdf",
                        "application/pdf",
                        purchase_contract.build_contract_pdf(
                            contract_order, username, profile, party_role
                        ),
                    ))
                db_manager.create_order_documents(
                    user_id, order_id, generated
                )
            documents = [
                item
                for item in db_manager.list_order_documents(user_id, order_id)
                if item["document_type"] in contract_types
            ]
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not store purchase contract for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("request.database_write_error"))
            return
        except purchase_contract.ContractGenerationError:
            logging.exception("Could not generate purchase contract for order %s", order_id)
            self._send_error_json(500, "contract_failed", self._t("order.contract_failed"))
            return
        self._send_json(
            {
                "documents": documents,
                "document": documents[0] if documents else None,
            },
            201 if missing_types else 200,
        )

    def _handle_download_order_document(self, user_id, order_id, document_type):
        try:
            document = db_manager.get_order_document(
                user_id, order_id, document_type
            )
        except db_manager.DatabaseError:
            logging.exception("Could not read document for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if document is None:
            self._send_error_json(404, "document_not_found", self._t("order.document_not_found"))
            return
        filename, content_type, content = document
        self._send_file(content, content_type, filename)

    def _handle_upload_related_document(self, user_id, order_id):
        try:
            if not db_manager.list_orders(user_id, order_id):
                self._send_error_json(404, "order_not_found", self._t("order.not_found"))
                return
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not read order %s for document upload", order_id)
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        uploaded_files = self._read_uploaded_files()
        if not uploaded_files:
            return
        for filename, _content_type, _content in uploaded_files:
            extension = Path(filename).suffix.lower()
            if (
                extension not in PDF_EXTENSIONS
                and extension not in IMAGE_MIME_TYPES
                and extension not in EXCEL_EXTENSIONS
            ):
                self._send_error_json(
                    415, "invalid_document_type", self._t("order.document.file_type")
                )
                return
        documents = []
        try:
            for filename, content_type, content in uploaded_files:
                documents.append(db_manager.create_order_related_document(
                    user_id,
                    order_id,
                    filename,
                    content_type,
                    content,
                    None,
                ))
        except db_manager.DatabaseError:
            logging.exception("Could not save related document for order %s", order_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_write_error")
            )
            return
        try:
            self._queue_pending_document_analysis(
                user_id, order_id, documents, self._locale()
            )
        except db_manager.DatabaseError:
            logging.exception("Could not queue document analysis for order %s", order_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_write_error")
            )
            return
        self._send_json({"documents": documents}, 201)

    def _analyze_related_document(
        self, user_id, order_id, document_id, locale
    ):
        analyze_related_document(user_id, order_id, document_id, locale)   
               
    def _queue_pending_document_analysis(
        self, user_id, order_id, documents, locale
    ):
        for document in documents:
            if document.get("analysis_status") != "pending":
                continue
            document_id = document["id"]
            with ANALYZING_RELATED_DOCUMENTS_LOCK:
                if document_id in ANALYZING_RELATED_DOCUMENTS:
                    continue
                ANALYZING_RELATED_DOCUMENTS.add(document_id)
            try:
                threading.Thread(
                    target=self._analyze_related_document,
                    args=(user_id, order_id, document_id, locale),
                    daemon=True,
                ).start()
            except RuntimeError:
                logging.exception("Could not start analysis for document %s", document_id)
                with ANALYZING_RELATED_DOCUMENTS_LOCK:
                    try:
                        db_manager.fail_order_related_analysis(document_id, user_id, order_id)
                    finally:
                        ANALYZING_RELATED_DOCUMENTS.discard(document_id)

    def _handle_retry_related_analysis(self, user_id, order_id, document_id):
        try:
            with ANALYZING_RELATED_DOCUMENTS_LOCK:
                result = db_manager.retry_order_related_analysis(
                    document_id, user_id, order_id
                )
            if result == "pending":
                self._queue_pending_document_analysis(
                    user_id, order_id,
                    [{"id": document_id, "analysis_status": "pending"}],
                    self._locale(),
                )
        except db_manager.DatabaseError:
            logging.exception("Could not retry analysis for document %s", document_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_write_error")
            )
            return
        if result == "not_found":
            self._send_error_json(
                404, "document_not_found", self._t("order.document_not_found")
            )
            return
        if result == "not_failed":
            self._send_error_json(
                409, "analysis_not_failed", self._t("order.document.retry_unavailable")
            )
            return
        self._send_json({"ok": True}, 202)

    def _handle_save_related_document_review(
        self, user_id, order_id, document_id
    ):
        fields = self._read_json()
        if fields is None:
            return
        if fields.keys() != {"summary", "recognized_text"}:
            self._send_error_json(
                400, "invalid_fields", self._t("request.invalid_form_content")
            )
            return
        try:
            updated = db_manager.update_order_related_review(
                document_id,
                user_id,
                order_id,
                fields["summary"],
                fields["recognized_text"],
            )
        except db_manager.DatabaseError:
            logging.exception("Could not save document review %s", document_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_write_error")
            )
            return
        if not updated:
            self._send_error_json(
                404, "document_not_found", self._t("order.document_not_found")
            )
            return
        self._send_json({"ok": True})

    def _handle_update_waybill(self, user_id, order_id, document_id=None, number=None):
        fields = self._read_json()
        if fields is None:
            return
        try:
            if number is not None:
                waybill = db_manager.update_waybill(user_id, order_id, number, fields)
            elif fields.keys() == {"mode", "BL_NUMBER"}:
                waybill = db_manager.bind_order_document(
                    user_id, order_id, document_id, fields["mode"], fields["BL_NUMBER"]
                )
            else:
                waybill = db_manager.upsert_waybill(
                    user_id, order_id, document_id, fields
                )
        except db_manager.WaybillBindingError as exc:
            self._send_error_json(409, str(exc), self._t(f"waybill.{exc}"))
            return
        except ValueError:
            self._send_error_json(
                400, "invalid_waybill", self._t("waybill.invalid")
            )
            return
        except db_manager.DatabaseError:
            logging.exception("Could not save waybill for order %s", order_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_write_error")
            )
            return
        if waybill is None:
            self._send_error_json(
                404, "document_not_found", self._t("order.document_not_found")
            )
            return
        self._send_json({"waybill": waybill})

    def _handle_generate_waybill_document(self, user_id, username, order_id, number, document_type):
        try:
            orders = db_manager.list_orders(user_id, order_id)
            waybill = next(
                (item for item in db_manager.list_waybills(user_id, order_id)
                 if item["BL_NUMBER"] == number),
                None,
            )
            if not orders or waybill is None:
                self._send_error_json(404, "waybill_not_found", self._t("waybill.not_found"))
                return
            profile = db_manager.get_user_profile(user_id)
            if profile is None:
                self._send_error_json(404, "user_not_found", self._t("profile.not_found"))
                return
            order = orders[0]
            roles = (
                ("supplier_intermediary", "intermediary_user")
                if order.get("intermediary_id") else ("direct",)
            )
            safe_number = re.sub(r"[^A-Za-z0-9._-]+", "-", number).strip(".-")[:60] or "waybill"
            is_invoice = document_type == "invoices"
            category = "commercial_invoice" if is_invoice else "packing_list"
            prefix = "invoice" if is_invoice else "packing-list"
            generate = import_invoice.build_invoice_pdf if is_invoice else import_packinglist.build_packinglist_pdf
            documents = [
                (
                    f"{prefix}-{order_id}-{safe_number}-{role.replace('_', '-')}.pdf",
                    generate(order, waybill, username, profile, role),
                )
                for role in roles
            ]
            if not db_manager.create_waybill_generated_documents(user_id, order_id, number, documents, category):
                self._send_error_json(404, "waybill_not_found", self._t("waybill.not_found"))
                return
        except import_invoice.InvalidInvoiceWeight:
            self._send_error_json(400, "invalid_invoice_weight", self._t("waybill.invoice_weight_invalid"))
            return
        except import_invoice.InvoiceGenerationError:
            logging.exception("Could not generate invoice for order %s", order_id)
            self._send_error_json(500, "invoice_failed", self._t("waybill.invoice_failed"))
            return
        except import_packinglist.InvalidPackingListWeight:
            self._send_error_json(400, "invalid_packing_list_weight", self._t("waybill.packing_weight_invalid"))
            return
        except import_packinglist.PackingListGenerationError:
            logging.exception("Could not generate packing list for order %s", order_id)
            self._send_error_json(500, "packing_list_failed", self._t("waybill.packing_failed"))
            return
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not save invoice for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("request.database_write_error"))
            return
        self._send_json({"ok": True}, 201)

    def _handle_create_goods_transfer(self, user_id, order_id, number):
        fields = self._read_json(array_fields=("containers",))
        if fields is None:
            return
        try:
            document_id = goods_transfer.create_transfer(user_id, order_id, number, fields)
        except goods_transfer.TransferError as error:
            messages = {
                "Waybill, warehouse receipt or sale allocation not found": "transfer.invalid_sale",
                "Container not found or already transferred": "transfer.already_outbound",
                "Container must be invoiced before transfer": "transfer.invoice_required_error",
                "Part of this receipt was already transferred": "transfer.partial_outbound",
                "Warehouse receipt has no containers": "transfer.invalid_receipt",
                "Invalid warehouse receipt": "transfer.invalid_receipt",
                "Invalid warehouse container numbers": "transfer.invalid_receipt",
                "Warehouse weight or unit is missing": "transfer.invalid_receipt",
                "Invalid weight": "transfer.invalid_receipt",
                "Invalid warehouse package count": "transfer.invalid_receipt",
                "Gross weight is less than net weight": "transfer.invalid_receipt",
                "Transfer text is too long to fit the notice": "transfer.text_invalid",
                "Transfer text cannot contain control characters": "transfer.text_invalid",
            }
            self._send_error_json(400, "invalid_transfer", self._t(messages.get(str(error), "transfer.invalid")))
            return
        except goods_transfer.TransferTemplateError:
            logging.exception("Could not render goods transfer notice for order %s", order_id)
            self._send_error_json(500, "transfer_template_failed", self._t("transfer.failed"))
            return
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not save goods transfer for order %s", order_id)
            self._send_error_json(500, "transfer_save_failed", self._t("transfer.failed"))
            return
        self._send_json({"document_id": document_id}, 201)

    def _handle_approve_goods_transfer(self, user_id, order_id, transfer_id, commit=False):
        try:
            result = goods_transfer.approve_transfer(
                user_id, order_id, transfer_id, commit=commit
            )
            if result is None:
                self._send_error_json(404, "transfer_not_found", self._t("transfer.not_found"))
                return
            self._send_json({"approval": result})
        except goods_transfer.TransferApprovalError as error:
            self._send_error_json(
                400,
                "transfer_approval_insufficient",
                self._t(
                    "transfer.approval_insufficient",
                    error=str(error),
                ),
            )
        except (ValueError, ArithmeticError, db_manager.DatabaseError):
            logging.exception("Could not approve goods transfer %s", transfer_id)
            self._send_error_json(
                500, "transfer_approval_failed", self._t("transfer.approval_failed")
            )

    def _handle_create_sale_invoice(self, user_id, order_id, number):
        fields = self._read_json(array_fields=("containers",))
        if fields is None:
            return
        try:
            invoice_id = sale_invoice.create_invoice(user_id, order_id, number, fields)
        except sale_invoice.SaleInvoiceError as error:
            key = "sale_invoice.already_invoiced" if str(error) == "Container already invoiced" else "sale_invoice.invalid"
            self._send_error_json(400, "invalid_sale_invoice", self._t(key))
            return
        except sale_invoice.SaleInvoiceTemplateError:
            logging.exception("Could not render sales invoice for order %s", order_id)
            self._send_error_json(500, "sale_invoice_template_failed", self._t("sale_invoice.failed"))
            return
        except (db_manager.DatabaseError, json.JSONDecodeError):
            logging.exception("Could not save sales invoice for order %s", order_id)
            self._send_error_json(500, "sale_invoice_save_failed", self._t("sale_invoice.failed"))
            return
        self._send_json({"invoice_id": invoice_id}, 201)

    def _handle_sale_invoice_file(self, user_id, order_id, invoice_id, kind):
        try:
            result = db_manager.get_sale_invoice_file(user_id, order_id, invoice_id, kind)
        except db_manager.DatabaseError:
            logging.exception("Could not read sales invoice %s", invoice_id)
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if result is None:
            self._send_error_json(404, "invoice_not_found", self._t("sale_invoice.not_found"))
            return
        number, pdf = result
        filename = f"{number}.pdf" if kind == "invoice" else f"{number}-packing-list.pdf"
        self._send_file(pdf, "application/pdf", filename)

    def _handle_delete_sale_invoice(self, user_id, order_id, invoice_id):
        try:
            deleted = db_manager.delete_sale_invoice(user_id, order_id, invoice_id)
        except db_manager.DatabaseError:
            logging.exception("Could not delete sales invoice %s", invoice_id)
            self._send_error_json(500, "database_error", self._t("sale_invoice.delete_failed"))
            return
        if not deleted:
            self._send_error_json(404, "invoice_not_found", self._t("sale_invoice.not_found"))
            return
        self._send_json({"ok": True})

    def _handle_delete_waybill(self, user_id, order_id, number):
        try:
            deleted = db_manager.delete_waybill(user_id, order_id, number)
        except db_manager.DatabaseError:
            logging.exception("Could not delete waybill for order %s", order_id)
            self._send_error_json(500, "database_error", self._t("request.delete_failed"))
            return
        if deleted is None:
            self._send_error_json(404, "waybill_not_found", self._t("waybill.not_found"))
        elif not deleted:
            self._send_error_json(409, "waybill_in_use", self._t("waybill.in_use"))
        else:
            self._send_json({"ok": True})

    def _handle_delete_related_document(self, user_id, order_id, document_id):
        try:
            deleted = db_manager.delete_order_related_document(
                user_id, order_id, document_id
            )
        except db_manager.DatabaseError:
            logging.exception("Could not delete related document %s", document_id)
            self._send_error_json(
                500, "database_error", self._t("request.delete_failed")
            )
            return
        if not deleted:
            self._send_error_json(
                404, "document_not_found", self._t("order.document_not_found")
            )
            return
        self._send_json({"ok": True})

    def _handle_download_related_document(self, user_id, order_id, document_id):
        try:
            document = db_manager.get_order_related_document(
                user_id, order_id, document_id
            )
        except db_manager.DatabaseError:
            logging.exception("Could not read related document %s", document_id)
            self._send_error_json(
                500, "database_error", self._t("request.database_read_error")
            )
            return
        if document is None:
            self._send_error_json(
                404, "document_not_found", self._t("order.document_not_found")
            )
            return
        filename, content_type, content = document
        self._send_file(content, content_type, filename)

    def _order_id(self, path):
        match = re.fullmatch(r"/api/orders/([1-9][0-9]{0,18})", path)
        if match is None or int(match.group(1)) >= 2 ** 63:
            return None
        return int(match.group(1))

    def _sales_order_id(self, path):
        match = re.fullmatch(r"/api/orders/([1-9][0-9]{0,18})/sales", path)
        if match is None or int(match.group(1)) >= 2 ** 63:
            return None
        return int(match.group(1))

    def _sale_match(self, path):
        match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/sales/([1-9][0-9]{0,18})", path
        )
        if match is None or any(int(value) >= 2 ** 63 for value in match.groups()):
            return None
        return tuple(int(value) for value in match.groups())

    def _sale_contract_match(self, path):
        match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/sales/"
            r"([1-9][0-9]{0,18})/contract",
            path,
        )
        if match is None or any(int(value) >= 2 ** 63 for value in match.groups()):
            return None
        return tuple(int(value) for value in match.groups())

    def _order_documents_match(self, path):
        match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/documents"
            r"(?:/([a-z_]+)(/content)?)?",
            path,
        )
        if match is None or int(match.group(1)) >= 2 ** 63:
            return None
        return int(match.group(1)), match.group(2), bool(match.group(3))

    def _related_document_match(self, path):
        match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/related-documents/([1-9][0-9]*)"
            r"(?:/content)?",
            path,
        )
        if match is None:
            return None
        return int(match.group(1)), int(match.group(2)), path.endswith("/content")

    def _handle_market_history(self, asset):
        try:
            result = outcall_api.get_market_history(asset)
        except outcall_api.InvalidMarketAsset:
            self._send_error_json(
                400,
                "invalid_market_asset",
                self._t("market.invalid_asset"),
            )
            return
        except outcall_api.MarketDataUnavailable:
            self._send_error_json(
                502,
                "market_history_unavailable",
                self._t("market.history_unavailable"),
            )
            return
        self._send_json(result)

    def _read_uploaded_files(self):
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json(400, "invalid_length", self._t("request.invalid_length"))
            return None
        if content_length <= 0:
            self._send_error_json(400, "missing_file", self._t("upload.select_file"))
            return None
        if content_length > MAX_UPLOAD_BYTES:
            self._send_error_json(413, "file_too_large", self._t("upload.too_large"))
            return None

        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            self._send_error_json(400, "invalid_content_type", self._t("upload.invalid_type"))
            return None
        request_body = self.rfile.read(content_length)
        if len(request_body) != content_length:
            self._send_error_json(400, "incomplete_upload", self._t("upload.incomplete"))
            return None
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
            + request_body
        )
        uploaded_files = [
            part
            for part in message.iter_parts()
            if part.get_content_disposition() == "form-data"
            and part.get_param("name", header="content-disposition") == "file"
            and part.get_filename()
        ]
        if not uploaded_files:
            self._send_error_json(400, "missing_file", self._t("upload.select_file"))
            return None

        return [
            (
                Path(uploaded_file.get_filename()).name,
                mimetypes.guess_type(uploaded_file.get_filename())[0]
                or "application/octet-stream",
                uploaded_file.get_payload(decode=True) or b"",
            )
            for uploaded_file in uploaded_files
        ]

    def _read_uploaded_file(self):
        uploaded_files = self._read_uploaded_files()
        return uploaded_files[0] if uploaded_files else None

    def _handle_upload(self, user_id):
        uploaded = self._read_uploaded_file()
        if uploaded is None:
            return
        filename, stored_content_type, file_bytes = uploaded
        try:
            upload_id, uploaded_at = db_manager.create_upload(
                user_id,
                filename,
                stored_content_type,
                file_bytes,
            )
        except db_manager.DatabaseError:
            logging.exception("Could not save uploaded file")
            self._send_error_json(500, "database_error", self._t("upload.database_failed"))
            return
        self._send_json(
            {
                "upload": {
                    "id": upload_id,
                    "filename": filename,
                    "content_type": stored_content_type,
                    "size_bytes": len(file_bytes),
                    "uploaded_at": uploaded_at,
                }
            },
            201,
        )

    def _upload_id(self, path, suffix=""):
        prefix = "/api/uploads/"
        if not path.startswith(prefix):
            return None
        value = path[len(prefix):]
        if suffix:
            if not value.endswith(suffix):
                return None
            value = value[:-len(suffix)]
        if not value.isdigit():
            return None
        return int(value)

    def _handle_content(self, upload_id, user_id, download):
        try:
            upload = db_manager.get_upload_content(upload_id, user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read uploaded file")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if upload is None:
            self._send_error_json(404, "file_not_found", self._t("request.file_not_found"))
            return
        filename, stored_content_type, file_bytes = upload
        extension = Path(filename).suffix.lower()
        content_type = (
            "application/pdf" if extension in PDF_EXTENSIONS
            else IMAGE_MIME_TYPES.get(extension, stored_content_type)
        )
        previewable = extension in PDF_EXTENSIONS or extension in IMAGE_MIME_TYPES
        disposition = "inline" if previewable and not download else "attachment"
        body = bytes(file_bytes)
        self.send_response(200)
        self._add_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header(
            "Content-Disposition",
            f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _handle_ai_analysis(self, upload_id, user_id):
        if not ai_analysis.AI_API_KEY or not ai_analysis.AI_MODEL:
            self._send_error_json(
                503,
                "ai.not_configured",
                self._t("ai.not_configured"),
            )
            return
        try:
            upload = db_manager.get_upload_for_ai(upload_id, user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read uploaded file for AI analysis")
            self._send_error_json(
                500,
                "database_error",
                self._t("request.database_read_error"),
            )
            return
        if upload is None:
            self._send_error_json(
                404,
                "file_not_found",
                self._t("request.file_not_found"),
            )
            return

        filename, file_bytes = upload
        try:
            messages = ai_analysis.build_ai_messages(
                filename,
                bytes(file_bytes),
                self._locale(),
            )
            analysis = ai_analysis.request_ai_completion(messages)
        except ai_analysis.AIAnalysisInputError as error:
            self._send_error_json(error.status, error.code, str(error))
            return
        except ai_analysis.AIProviderError as error:
            self._send_error_json(
                error.status,
                error.code,
                self._t(error.code),
            )
            return
        analyzed_at = datetime.now(timezone.utc).isoformat()
        try:
            affected_rows = db_manager.save_ai_analysis(
                upload_id,
                user_id,
                analysis,
                ai_analysis.AI_MODEL,
                analyzed_at,
            )
        except db_manager.DatabaseError:
            logging.exception("Could not save AI analysis")
            self._send_error_json(
                500,
                "database_error",
                self._t("request.database_write_error"),
            )
            return
        if affected_rows != 1:
            self._send_error_json(
                404,
                "file_not_found",
                self._t("request.file_not_found"),
            )
            return
        self._send_json(
            {
                "analysis": {
                    "type": "ai",
                    "text": analysis,
                    "model": ai_analysis.AI_MODEL,
                    "analyzed_at": analyzed_at,
                }
            }
        )

    def do_OPTIONS(self):
        origin = self.headers.get("Origin")
        if origin and origin not in CORS_ORIGINS:
            self._send_error_json(403, "origin_not_allowed", "This origin is not allowed.")
            return
        self.send_response(204)
        self._add_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlsplit(self.path)
        order_payments_id = self._order_payments_match(parsed.path)
        if order_payments_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_order_payments(user[0], order_payments_id)
            return
        approval_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/goods-transfers/([1-9][0-9]{0,18})/approve",
            parsed.path,
        )
        if approval_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_approve_goods_transfer(
                    user[0], int(approval_match.group(1)),
                    int(approval_match.group(2)),
                )
            return
        sale_receipts_id = self._sale_receipts_match(parsed.path)
        if sale_receipts_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sale_receipts(user[0], sale_receipts_id)
            return
        invoice_file_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/sale-invoices/([1-9][0-9]{0,18})/(invoice|packing-list)",
            parsed.path,
        )
        if invoice_file_match is not None and all(
            int(invoice_file_match.group(i)) < 2 ** 63 for i in (1, 2)
        ):
            user = self._require_user()
            if user is not None:
                self._handle_sale_invoice_file(
                    user[0], int(invoice_file_match.group(1)), int(invoice_file_match.group(2)),
                    invoice_file_match.group(3),
                )
            return
        sale_contract_match = self._sale_contract_match(parsed.path)
        if sale_contract_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_generate_sale_contract(user[0], *sale_contract_match)
            return
        if parsed.path == "/api/health":
            self._send_json({"status": "ok"})
            return
        if parsed.path == "/api/translations":
            requested_locale = parse_qs(parsed.query).get("locale", [""])[0]
            locale = get_locale(self.headers.get("Accept-Language", ""), requested_locale)
            self._send_json({"locale": locale, "messages": get_messages(locale)})
            return
        if parsed.path == "/api/market-prices":
            self._handle_market_prices()
            return
        if parsed.path == "/api/market-history":
            asset = parse_qs(parsed.query).get("asset", [""])[0]
            self._handle_market_history(asset)
            return
        if parsed.path == "/api/cotton-quotations":
            user = self._require_user()
            if user is not None:
                self._handle_cotton_quotations(user[0])
            return
        if parsed.path == "/api/orders":
            user = self._require_user()
            if user is not None:
                self._handle_list_orders(user[0])
            return
        if parsed.path == "/api/sales":
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0])
            return
        sales_order_id = self._sales_order_id(parsed.path)
        if sales_order_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0], sales_order_id)
            return
        if parsed.path == "/api/company-profiles":
            user = self._require_user()
            if user is not None:
                self._handle_company_profiles(user[0])
            return
        if parsed.path == "/api/waybills":
            user = self._require_user()
            if user is not None:
                self._handle_list_waybills(user[0])
            return
        if parsed.path == "/api/suppliers":
            user = self._require_user()
            if user is not None:
                self._handle_list_suppliers(user[0])
            return
        if parsed.path == "/api/user-profile":
            user = self._require_user()
            if user is not None:
                self._handle_user_profile(user[0])
            return
        if parsed.path == "/api/accounts":
            user = self._require_user()
            if user is not None:
                self._handle_accounts(user[0])
            return
        
        if parsed.path == "/api/mail":
            user = self._require_user()
            if user is not None:
                self._handle_mail(user[0])
            return
        mail_analysis_match = re.fullmatch(
            r"/api/mail/([1-9][0-9]{0,18})/attachments/([1-9][0-9]{0,18})/analysis",
            parsed.path,
        )
        if mail_analysis_match and all(int(value) < 2 ** 63 for value in mail_analysis_match.groups()):
            user = self._require_user()
            if user is not None:
                self._handle_mail_analysis(user[0], int(mail_analysis_match[1]), int(mail_analysis_match[2]))
            return
        mail_match = re.fullmatch(
            r"/api/mail/([1-9][0-9]{0,18})(?:/attachments/([1-9][0-9]{0,18}))?",
            parsed.path,
        )
        if mail_match is not None and all(
            value is None or int(value) < 2 ** 63 for value in mail_match.groups()
        ):
            user = self._require_user()
            if user is not None:
                self._handle_mail(
                    user[0], int(mail_match.group(1)),
                    int(mail_match.group(2)) if mail_match.group(2) else None,
                )
            return
        related_document_match = self._related_document_match(parsed.path)
        if related_document_match is not None:
            user = self._require_user()
            if user is not None:
                order_id, document_id, download = related_document_match
                if download:
                    self._handle_download_related_document(
                        user[0], order_id, document_id
                    )
                else:
                    self._send_json({
                        "documents": db_manager.list_order_related_documents(
                            user[0], order_id
                        )
                    })
            return
        documents_match = self._order_documents_match(parsed.path)
        if documents_match is not None:
            user = self._require_user()
            if user is not None:
                order_id, document_type, download = documents_match
                if document_type is None:
                    self._handle_list_order_documents(user[0], order_id)
                elif download:
                    self._handle_download_order_document(
                        user[0], order_id, document_type
                    )
                else:
                    self._send_error_json(
                        404, "not_found", self._t("request.page_not_found")
                    )
            return
        order_id = self._order_id(parsed.path)
        if order_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_list_orders(user[0], order_id)
            return
        if parsed.path == "/api/session":
            try:
                user = auth_manager.get_current_user(
                    self.headers.get("Cookie", "")
                )
            except db_manager.DatabaseError:
                logging.exception("Could not read the current session")
                self._send_error_json(500, "database_error", self._t("request.database_read_error"))
                return
            self._send_json(
                {
                    "authenticated": user is not None,
                    "user": (
                        {"id": user[0], "username": user[1]} if user is not None else None
                    ),
                    "locale": self._locale(),
                }
            )
            return

        if not parsed.path.startswith("/api/uploads"):
            self._send_error_json(404, "not_found", self._t("request.page_not_found"))
            return
        user = self._require_user()
        if user is None:
            return
        user_id = user[0]
        if parsed.path == "/api/uploads":
            try:
                uploads = db_manager.list_uploads(user_id)
            except db_manager.DatabaseError:
                logging.exception("Could not list uploaded files")
                self._send_error_json(500, "database_error", self._t("request.database_read_error"))
                return
            self._send_json(
                {
                    "uploads": [
                        {
                            "id": row[0],
                            "filename": row[1],
                            "content_type": row[2],
                            "size_bytes": row[3],
                            "uploaded_at": row[4],
                        }
                        for row in uploads
                    ]
                }
            )
            return

        content_upload_id = self._upload_id(parsed.path, "/content")
        if content_upload_id is not None:
            download = parse_qs(parsed.query).get("download") == ["1"]
            self._handle_content(content_upload_id, user_id, download)
            return
        upload_id = self._upload_id(parsed.path)
        if upload_id is None:
            self._send_error_json(404, "not_found", self._t("request.file_not_found"))
            return
        try:
            upload = db_manager.get_upload_details(upload_id, user_id)
        except db_manager.DatabaseError:
            logging.exception("Could not read uploaded file metadata")
            self._send_error_json(500, "database_error", self._t("request.database_read_error"))
            return
        if upload is None:
            self._send_error_json(404, "file_not_found", self._t("request.file_not_found"))
            return
        (
            filename,
            content_type,
            size_bytes,
            uploaded_at,
            file_bytes,
            ai_analysis,
            ai_model,
            ai_analyzed_at,
        ) = upload
        locale = self._locale()
        include_analysis = parse_qs(parsed.query).get("analyze") == ["1"]
        analysis = build_analysis(filename, file_bytes, locale) if include_analysis else None
        cotton_quotation_import = None
        if analysis is not None and analysis.get("type") == "excel":
            try:
                cotton_quotation_import = db_manager.import_uploaded_cotton_quotations(
                    upload_id,
                    filename,
                    bytes(file_bytes),
                )
            except (ExcelAnalysisError, db_manager.DatabaseError):
                logging.exception(
                    "Could not import cotton quotations from upload %s", upload_id
                )
                self._send_error_json(
                    500,
                    "cotton_quotation_import_failed",
                    self._t("market.cotton_import_failed"),
                )
                return
        response = {
            "upload": {
                "id": upload_id,
                "filename": filename,
                "content_type": content_type,
                "size_bytes": size_bytes,
                "uploaded_at": uploaded_at,
            },
            "preview": build_preview(filename, upload_id, file_bytes, locale),
            "analysis": analysis,
            "cotton_quotation_import": cotton_quotation_import,
            "ai_analysis": (
                {
                    "type": "ai",
                    "text": ai_analysis,
                    "model": ai_model,
                    "analyzed_at": ai_analyzed_at,
                }
                if ai_analysis is not None
                else None
            ),
        }
        self._send_json(response)

    def do_POST(self):
        parsed = urlsplit(self.path)
        mail_analysis_match = re.fullmatch(
            r"/api/mail/([1-9][0-9]{0,18})/attachments/([1-9][0-9]{0,18})/analysis",
            parsed.path,
        )
        if mail_analysis_match and all(int(value) < 2 ** 63 for value in mail_analysis_match.groups()):
            user = self._require_user()
            if user is not None:
                self._handle_mail_analysis(user[0], int(mail_analysis_match[1]), int(mail_analysis_match[2]), save=True)
            return
        if parsed.path in {"/api/mail-reading-key", "/api/mail-reading-key/reveal"}:
            user = self._require_user()
            if user is not None:
                self._handle_mail_key_view(user[0], parsed.path.endswith("/reveal"))
            return
        mail_attachment_match = re.fullmatch(
            r"/api/mail/([1-9][0-9]{0,18})/attachments/([1-9][0-9]{0,18})/(associate|retry)",
            parsed.path,
        )
        if mail_attachment_match:
            user = self._require_user()
            if user is not None:
                self._handle_mail_attachment(
                    user[0], int(mail_attachment_match[1]), int(mail_attachment_match[2]),
                    mail_attachment_match[3],
                )
            return
        order_payments_id = self._order_payments_match(parsed.path)
        if order_payments_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_order_payments(user[0], order_payments_id)
            return
        approval_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/goods-transfers/([1-9][0-9]{0,18})/approve",
            parsed.path,
        )
        if approval_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_approve_goods_transfer(
                    user[0], int(approval_match.group(1)),
                    int(approval_match.group(2)),
                    True,
                )
            return
        sale_receipts_id = self._sale_receipts_match(parsed.path)
        if sale_receipts_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sale_receipts(user[0], sale_receipts_id)
            return
        if parsed.path in {"/api/mail-verification", "/api/mail-verification/confirm"}:
            user = self._require_user()
            if user is not None:
                self._handle_mail_verification(user[0], parsed.path.endswith("/confirm"))
            return
        invoice_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/waybills/([^/]+)/sale-invoices", parsed.path
        )
        if invoice_match is not None and int(invoice_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_create_sale_invoice(
                    user[0], int(invoice_match.group(1)), unquote(invoice_match.group(2))
                )
            return
        transfer_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/waybills/([^/]+)/goods-transfers", parsed.path
        )
        if transfer_match is not None and int(transfer_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_create_goods_transfer(
                    user[0], int(transfer_match.group(1)), unquote(transfer_match.group(2)),
                )
            return
        sales_order_id = self._sales_order_id(parsed.path)
        if sales_order_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0], sales_order_id)
            return
        if parsed.path == "/api/sales":
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0])
            return
        if parsed.path == "/api/company-profiles":
            user = self._require_user()
            if user is not None:
                self._handle_company_profiles(user[0])
            return
        generated_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/waybills/([^/]+)/(invoices|packing-lists)", parsed.path
        )
        if generated_match is not None and int(generated_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_generate_waybill_document(
                    user[0], user[1], int(generated_match.group(1)),
                    unquote(generated_match.group(2)), generated_match.group(3),
                )
            return
        retry_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/related-documents/"
            r"([1-9][0-9]{0,18})/analysis", parsed.path
        )
        if retry_match is not None and all(
            int(value) < 2 ** 63 for value in retry_match.groups()
        ):
            user = self._require_user()
            if user is not None:
                self._handle_retry_related_analysis(
                    user[0], int(retry_match.group(1)), int(retry_match.group(2))
                )
            return
        if parsed.path == "/api/suppliers":
            user = self._require_user()
            if user is not None:
                self._handle_create_supplier(user[0])
            return
        documents_match = self._order_documents_match(parsed.path)
        if documents_match is not None:
            order_id, document_type, download = documents_match
            if document_type in {"purchase_contract", "related_documents"} and not download:
                user = self._require_user()
                if user is not None:
                    if document_type == "purchase_contract":
                        self._handle_generate_purchase_contract(
                            user[0], user[1], order_id
                        )
                    else:
                        self._handle_upload_related_document(user[0], order_id)
                return
        if parsed.path == "/api/sudan-cotton-pricing":
            self._handle_sudan_cotton_pricing()
            return
        if parsed.path == "/api/product-pricing":
            self._handle_product_purchase_pricing()
            return
        if parsed.path == "/api/auth":
            self._handle_auth()
            return
        if parsed.path == "/api/logout":
            self._handle_logout()
            return
        if parsed.path == "/api/orders":
            user = self._require_user()
            if user is not None:
                self._handle_create_order(user[0])
            return
        ai_analysis_upload_id = self._upload_id(
            parsed.path,
            "/ai-analysis",
        )
        if ai_analysis_upload_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_ai_analysis(ai_analysis_upload_id, user[0])
            return
        if parsed.path != "/api/uploads":
            self._send_error_json(404, "not_found", self._t("request.page_not_found"))
            return
        user = self._require_user()
        if user is not None:
            self._handle_upload(user[0])

    def do_PATCH(self):
        parsed = urlsplit(self.path)
        order_payments_id = self._order_payments_match(parsed.path)
        if order_payments_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_order_payments(user[0], order_payments_id)
            return
        sale_receipts_id = self._sale_receipts_match(parsed.path)
        if sale_receipts_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sale_receipts(user[0], sale_receipts_id)
            return
        profit_match = re.fullmatch(r"/api/orders/([1-9][0-9]{0,18})/sales-profit-inputs", parsed.path)
        if profit_match is not None and int(profit_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_update_sales_profit_inputs(user[0], int(profit_match.group(1)))
            return
        supplier_match = re.fullmatch(r"/api/suppliers/([1-9][0-9]{0,18})", parsed.path)
        if supplier_match is not None and int(supplier_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_update_supplier(user[0], int(supplier_match.group(1)))
            return
        sale_match = self._sale_match(parsed.path)
        if sale_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0], *sale_match)
            return
        global_sale_match = re.fullmatch(
            r"/api/sales/([1-9][0-9]{0,18})", parsed.path
        )
        if global_sale_match is not None:
            user = self._require_user()
            if user is not None and int(global_sale_match.group(1)) < 2 ** 63:
                self._handle_sales(user[0], None, int(global_sale_match.group(1)))
            return
        profile_match = re.fullmatch(r"/api/company-profiles/([1-9][0-9]{0,18})", parsed.path)
        if profile_match is not None and int(profile_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_company_profiles(user[0], int(profile_match.group(1)))
            return
        number_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/waybills/([^/]+)", parsed.path
        )
        if number_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_update_waybill(
                    user[0], int(number_match.group(1)),
                    number=unquote(number_match.group(2)),
                )
            return
        waybill_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/related-documents/"
            r"([1-9][0-9]*)/waybill",
            parsed.path,
        )
        if waybill_match is not None and all(int(value) < 2 ** 63 for value in waybill_match.groups()):
            user = self._require_user()
            if user is not None:
                self._handle_update_waybill(
                    user[0], int(waybill_match.group(1)),
                    int(waybill_match.group(2)),
                )
            return
        related_document_match = self._related_document_match(parsed.path)
        if related_document_match is not None:
            order_id, document_id, download = related_document_match
            if download:
                self._send_error_json(
                    404, "not_found", self._t("request.page_not_found")
                )
                return
            user = self._require_user()
            if user is not None:
                self._handle_save_related_document_review(
                    user[0], order_id, document_id
                )
            return
        if parsed.path == "/api/user-profile":
            user = self._require_user()
            if user is not None:
                self._handle_update_user_profile(user[0])
            return
        if parsed.path == "/api/user-password":
            user = self._require_user()
            if user is not None:
                self._handle_change_password(user[0], user[1])
            return
        order_id = self._order_id(parsed.path)
        if order_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_update_order(user[0], order_id)
            return
        match = re.fullmatch(r"/api/cotton-quotations/([1-9][0-9]{0,18})", parsed.path)
        if match is None:
            self._send_error_json(404, "not_found", self._t("request.page_not_found"))
            return
        row_number = int(match.group(1))
        if row_number >= 2 ** 63:
            self._send_error_json(404, "not_found", self._t("request.page_not_found"))
            return
        user = self._require_user()
        if user is not None:
            self._handle_update_cotton_quotation(row_number, user[0])

    def do_DELETE(self):
        parsed = urlsplit(self.path)
        for kind, parent_id in (
            ("receipts", self._sale_receipts_match(parsed.path)),
            ("payments", self._order_payments_match(parsed.path)),
        ):
            if parent_id is None or not re.search(rf"/{kind}/[0-9]+$", parsed.path):
                continue
            user = self._require_user()
            if user is None:
                return
            upload_id = int(parsed.path.rsplit("/", 1)[1])
            try:
                if upload_id < 2 ** 63 and db_manager.discard_financial_upload(
                    kind, user[0], parent_id, upload_id
                ):
                    self._send_json({"ok": True})
                else:
                    self._send_error_json(404, "file_not_found", self._t("request.file_not_found"))
            except db_manager.DatabaseError:
                logging.exception("Could not discard %s upload %s", kind, upload_id)
                self._send_error_json(500, "database_error", self._t("request.delete_failed"))
            return
        number_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/waybills/([^/]+)", parsed.path
        )
        if number_match is not None and int(number_match.group(1)) < 2 ** 63:
            user = self._require_user()
            if user is not None:
                self._handle_delete_waybill(
                    user[0], int(number_match.group(1)), unquote(number_match.group(2))
                )
            return
        invoice_match = re.fullmatch(
            r"/api/orders/([1-9][0-9]{0,18})/sale-invoices/([1-9][0-9]{0,18})", parsed.path
        )
        if invoice_match is not None and all(int(invoice_match.group(i)) < 2 ** 63 for i in (1, 2)):
            user = self._require_user()
            if user is not None:
                self._handle_delete_sale_invoice(
                    user[0], int(invoice_match.group(1)), int(invoice_match.group(2))
                )
            return
        sale_match = self._sale_match(parsed.path)
        if sale_match is not None:
            user = self._require_user()
            if user is not None:
                self._handle_sales(user[0], *sale_match)
            return
        global_sale_match = re.fullmatch(
            r"/api/sales/([1-9][0-9]{0,18})", parsed.path
        )
        if global_sale_match is not None:
            user = self._require_user()
            if user is not None and int(global_sale_match.group(1)) < 2 ** 63:
                self._handle_sales(user[0], None, int(global_sale_match.group(1)))
            return
        related_document_match = self._related_document_match(parsed.path)
        if related_document_match is not None:
            order_id, document_id, download = related_document_match
            if download:
                self._send_error_json(
                    404, "not_found", self._t("request.page_not_found")
                )
                return
            user = self._require_user()
            if user is not None:
                self._handle_delete_related_document(
                    user[0], order_id, document_id
                )
            return
        order_id = self._order_id(parsed.path)
        if order_id is not None:
            user = self._require_user()
            if user is not None:
                self._handle_delete_order(user[0], order_id)
            return
        upload_id = self._upload_id(parsed.path)
        if upload_id is None:
            self._send_error_json(404, "not_found", self._t("request.file_not_found"))
            return
        user = self._require_user()
        if user is None:
            return
        try:
            affected_rows = db_manager.delete_upload(upload_id, user[0])
        except db_manager.DatabaseError:
            logging.exception("Could not delete uploaded file")
            self._send_error_json(500, "database_error", self._t("request.delete_failed"))
            return
        if affected_rows == 0:
            self._send_error_json(404, "file_not_found", self._t("request.file_not_found"))
            return
        self._send_json({"ok": True})


def main():
    db_manager.initialize_database()
    db_manager.purge_abandoned_financial_uploads()
    pending = db_manager.prepare_origin_certificate_reanalysis()
    address = (SERVER_HOST, SERVER_PORT)
    server = HTTPServer(address, ApiHandler)
    console_locale = get_locale(os.environ.get("LANG", ""))
    mail_stop = None
    mail_worker = None
    try:
        if pending:
            threading.Thread(
                target=resume_pending_document_analysis,
                args=(pending, console_locale), daemon=True,
            ).start()
        mail_address = os.environ.get("MAIL_ADDRESS", "").strip()
        mail_password = os.environ.get("MAIL_PASSWORD", "").strip()
        if mail_address and mail_password:
            mail_stop = threading.Event()
            mail_worker = threading.Thread(
                target=mail_server.run_polling,
                args=(mail_address, mail_password, db_manager.DATABASE_PATH, mail_stop),
                name="mail-poller",
                daemon=True,
            )
            mail_worker.start()
        else:
            logging.warning("Mail polling disabled: MAIL_ADDRESS and MAIL_PASSWORD must be configured")
        print(translate(console_locale, "server.started", url=f"http://{address[0]}:{address[1]}"))
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n" + translate(console_locale, "server.stopped"))
    finally:
        if mail_stop is not None and mail_worker is not None:
            mail_stop.set()
            if mail_worker.ident is not None:
                mail_worker.join(timeout=1)
                if mail_worker.is_alive():
                    logging.warning("Mail polling is still finishing during API shutdown")
        server.server_close()


if __name__ == "__main__":
    main()
