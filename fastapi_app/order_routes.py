"""Native FastAPI routes for orders, sales, payments and shipping documents."""

import json
import logging
from pathlib import Path
import re
import threading
from urllib.error import URLError
from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

import api_server
from business_managers.contract_maker import sale_invoice
import db_manager
from business_managers import (
    goods_transfer,
    mail_attachments,
    order_manager,
    order_progress,
    outcall_api,
    receipt_manager,
    sale_manager,
)
import business_managers.contract_maker.domestic_sale_contract as domestic_sale_contract
import business_managers.contract_maker.import_invoice as import_invoice
import business_managers.contract_maker.import_packinglist as import_packinglist
import business_managers.contract_maker.purchase_contract as purchase_contract
from docs_analysis.excel_analysis import EXCEL_EXTENSIONS
from docs_analysis.image_analysis import IMAGE_MIME_TYPES
from docs_analysis.pdf_analysis import PDF_EXTENSIONS
from fastapi_app.common import (
    ApiError,
    file_response,
    json_response,
    locale,
    message,
    read_json,
    read_uploads,
    require_user,
)


class _ApiRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except ApiError as error:
                return json_response(
                    {"error": {"code": error.code, "message": error.message}},
                    error.status,
                )

        return handle


router = APIRouter(route_class=_ApiRoute)

_ANALYZING_RELATED_DOCUMENTS = api_server.ANALYZING_RELATED_DOCUMENTS
_ANALYZING_RELATED_DOCUMENTS_LOCK = api_server.ANALYZING_RELATED_DOCUMENTS_LOCK
_ANALYZING_RECEIPTS = api_server.ANALYZING_RECEIPTS


def _error(request, status, code, key):
    raise ApiError(status, code, message(request, key))


def _not_found(request):
    _error(request, 404, "not_found", "request.page_not_found")


def _parse_id(request, value, *, allow_zero=False):
    if not re.fullmatch(r"[0-9]+", value):
        _not_found(request)
    parsed = int(value)
    if (parsed == 0 and not allow_zero) or parsed >= 2**63:
        _not_found(request)
    return parsed


def _parse_positive_path_id(request, value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        _not_found(request)
    return _parse_id(request, value)


def _waybill_number(request, suffix=""):
    raw_path = request.scope["raw_path"].decode("latin-1")
    match = re.fullmatch(
        r"/api/orders/[1-9][0-9]{0,18}/waybills/([^/]+)" + re.escape(suffix),
        raw_path,
    )
    if match is None:
        _not_found(request)
    return unquote(match.group(1))


async def _json(request, *, array_fields=(), object_fields=()):
    return await read_json(
        request, array_fields=array_fields, object_fields=object_fields
    )


async def _ensure_creation_exchange_rate(request, fields, key):
    if fields.get(key):
        return
    try:
        fields[key] = str(await run_in_threadpool(outcall_api.get_usd_cny_rate))
    except (URLError, TimeoutError, OSError, ValueError, TypeError) as error:
        logging.warning("Could not retrieve USD/CNY rate: %s", type(error).__name__)
        raise ApiError(
            503, "exchange_rate_unavailable", message(request, "market.fx_unavailable")
        ) from error


def _analyze_sale_receipt_upload(user_id, upload_id):
    api_server.analyze_sale_receipt_upload(user_id, upload_id)


def _analyze_order_payment_upload(user_id, upload_id):
    api_server.analyze_order_payment_upload(user_id, upload_id)


def _analyze_related_document(user_id, order_id, document_id, language):
    api_server.analyze_related_document(user_id, order_id, document_id, language)


def _queue_pending_document_analysis(user_id, order_id, documents, language):
    for document in documents:
        if document.get("analysis_status") != "pending":
            continue
        document_id = document["id"]
        with _ANALYZING_RELATED_DOCUMENTS_LOCK:
            if document_id in _ANALYZING_RELATED_DOCUMENTS:
                continue
            _ANALYZING_RELATED_DOCUMENTS.add(document_id)
        try:
            threading.Thread(
                target=_analyze_related_document,
                args=(user_id, order_id, document_id, language),
                daemon=True,
            ).start()
        except RuntimeError:
            logging.exception("Could not start analysis for document %s", document_id)
            with _ANALYZING_RELATED_DOCUMENTS_LOCK:
                try:
                    db_manager.fail_order_related_analysis(
                        document_id, user_id, order_id
                    )
                finally:
                    _ANALYZING_RELATED_DOCUMENTS.discard(document_id)


@router.get("/api/orders")
def list_orders(request: Request):
    user_id = require_user(request)[0]
    try:
        orders = db_manager.list_orders(user_id)
        sale_manager.add_order_sales_profits(user_id, orders)
        for order in orders:
            order["progress"] = order_progress.get_order_progress(
                user_id, order["id"]
            )
            if order["progress"] is None:
                raise db_manager.DatabaseError(
                    "Order disappeared while reading progress"
                )
    except (db_manager.DatabaseError, json.JSONDecodeError):
        logging.exception("Could not read orders")
        _error(request, 500, "database_error", "request.database_read_error")
    return json_response({"orders": orders})


@router.post("/api/orders")
async def create_order(request: Request):
    user_id = require_user(request)[0]
    fields = await _json(request)
    await _ensure_creation_exchange_rate(request, fields, "pricing_fx_cny_per_usd")
    try:
        order_id = order_manager.create_order(user_id, fields)
    except db_manager.QuotationAlreadyOrdered as error:
        raise ApiError(
            409, "quotation_already_ordered", message(request, "order.already_ordered")
        ) from error
    except mail_attachments.AttachmentError as error:
        keys = {
            "mail_key_required": "mail.key_required",
            "bl_number_conflict": "mail.bl_number_conflict",
            "missing_bl_number": "mail.missing_bl_number",
            "bl_number_mismatch": "mail.bl_number_mismatch",
        }
        status = 404 if str(error) == "not_found" else 409
        raise ApiError(
            status,
            str(error),
            message(request, keys.get(str(error), "mail.process_failed")),
        ) from error
    except (ValueError, OverflowError) as error:
        raise ApiError(400, "invalid_order", message(request, "order.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not save order")
        raise ApiError(500, "database_error", message(request, "order.save_failed")) from error
    return json_response({"order": {"id": order_id}}, 201)


@router.get("/api/orders/{order_id}")
def get_order(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    try:
        orders = db_manager.list_orders(user_id, parsed_id)
        progress = (
            order_progress.get_order_progress(user_id, parsed_id) if orders else None
        )
        sale_manager.add_order_sales_profits(user_id, orders)
    except (db_manager.DatabaseError, json.JSONDecodeError):
        logging.exception("Could not read orders")
        _error(request, 500, "database_error", "request.database_read_error")
    if not orders or progress is None:
        _error(request, 404, "order_not_found", "order.not_found")
    return json_response({"order": orders[0], "progress": progress})


@router.patch("/api/orders/{order_id}")
async def update_order(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    try:
        updated = order_manager.update_order(user_id, parsed_id, fields)
    except (ValueError, OverflowError) as error:
        raise ApiError(400, "invalid_order", message(request, "order.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not update order")
        raise ApiError(500, "database_error", message(request, "order.save_failed")) from error
    if not updated["updated"]:
        _error(request, 404, "order_not_found", "order.not_found")
    return json_response({
        "ok": True,
        "purchase_contract_deleted": bool(updated["purchase_contract_deleted"]),
    })


@router.delete("/api/orders/{order_id}")
def delete_order(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    try:
        deleted = db_manager.delete_order(user_id, parsed_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not delete order")
        raise ApiError(500, "database_error", message(request, "request.delete_failed")) from error
    if not deleted:
        _error(request, 404, "order_not_found", "order.not_found")
    return json_response({"ok": True})


@router.patch("/api/orders/{order_id}/sales-profit-inputs")
async def update_sales_profit_inputs(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    try:
        updated = sale_manager.save_sales_profit_inputs(user_id, parsed_id, fields)
    except ValueError as error:
        raise ApiError(
            400,
            "invalid_sales_profit_inputs",
            message(request, "order.sales_profit_inputs_invalid"),
        ) from error
    except db_manager.DatabaseError as error:
        logging.exception(
            "Could not update sales profit inputs for order %s", parsed_id
        )
        raise ApiError(500, "database_error", message(request, "order.save_failed")) from error
    if not updated:
        _error(request, 404, "order_not_found", "order.not_found")
    return json_response({"ok": True})


@router.get("/api/suppliers")
def list_suppliers(request: Request):
    user_id = require_user(request)[0]
    try:
        suppliers = db_manager.list_suppliers(user_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not list suppliers")
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    return json_response({"suppliers": suppliers})


@router.post("/api/suppliers")
async def create_supplier(request: Request):
    user_id = require_user(request)[0]
    fields = await _json(request)
    try:
        supplier = db_manager.create_supplier(user_id, fields)
    except ValueError as error:
        raise ApiError(
            400, "invalid_supplier", message(request, "supplier.invalid")
        ) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not create supplier")
        raise ApiError(
            500, "database_error", message(request, "supplier.save_failed")
        ) from error
    return json_response({"supplier": supplier}, 201)


@router.patch("/api/suppliers/{supplier_id}")
async def update_supplier(request: Request, supplier_id: str):
    parsed_id = _parse_positive_path_id(request, supplier_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    try:
        supplier = db_manager.update_supplier(user_id, parsed_id, fields)
    except ValueError as error:
        raise ApiError(400, "supplier_invalid", message(request, "supplier.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not update supplier %s", parsed_id)
        raise ApiError(
            500, "supplier_save_failed", message(request, "supplier.save_failed")
        ) from error
    if supplier is None:
        _error(request, 404, "supplier_not_found", "supplier.required")
    return json_response({"supplier": supplier})


@router.get("/api/waybills")
def list_waybills(request: Request):
    user_id = require_user(request)[0]
    try:
        waybills = db_manager.list_waybills(user_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not read waybills")
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    return json_response({"waybills": waybills})


@router.get("/api/company-profiles")
async def list_company_profiles(request: Request):
    user_id = require_user(request)[0]
    try:
        return json_response({"profiles": sale_manager.list_profiles(user_id)})
    except db_manager.DatabaseError as error:
        logging.exception("Could not read company profiles")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error


@router.post("/api/company-profiles")
@router.patch("/api/company-profiles/{profile_id}")
async def save_company_profile(request: Request, profile_id: str | None = None):
    parsed_id = _parse_positive_path_id(request, profile_id) if profile_id is not None else None
    user_id = require_user(request)[0]
    fields = await read_json(request)
    try:
        saved = sale_manager.save_profile(user_id, fields, parsed_id)
    except ValueError as error:
        raise ApiError(400, "invalid_profile", message(request, "sale.profile_invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not save company profile")
        raise ApiError(500, "database_error", message(request, "profile.save_failed")) from error
    if saved is None:
        raise ApiError(404, "profile_not_found", message(request, "profile.not_found"))
    return json_response({"id": saved}, 201 if parsed_id is None else 200)


def _sales_result(request, user_id, order_id=None, sale_id=None):
    try:
        sales = sale_manager.list_sales(user_id, order_id)
    except sale_manager.OrderNotFound as error:
        raise ApiError(404, "order_not_found", message(request, "order.not_found")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not read sales for order %s", order_id)
        raise ApiError(500, "database_error", message(request, "sale.save_failed")) from error
    return sales


async def _mutate_sale(request, user_id, order_id=None, sale_id=None):
    fields = await _json(request, array_fields=("waybills",))
    if request.method == "POST":
        await _ensure_creation_exchange_rate(request, fields, "fx_cny_per_usd")
    try:
        if request.method == "POST":
            created_id = sale_manager.create_sale(user_id, order_id, fields)
            return json_response({"sale": {"id": created_id}}, 201)
        saved = sale_manager.save_sale(user_id, order_id, fields, sale_id)
        if saved is None:
            _error(request, 404, "sale_not_found", "sale.not_found")
        return json_response({"sale": {"id": saved}})
    except sale_manager.OrderNotFound as error:
        raise ApiError(404, "order_not_found", message(request, "order.not_found")) from error
    except sale_manager.SaleInventoryError as error:
        raise ApiError(
            400,
            "insufficient_waybill_stock",
            message(request, "sale.insufficient_stock"),
        ) from error
    except sale_manager.SaleDeliveredError as error:
        raise ApiError(
            400,
            "sale_already_delivered",
            message(request, "sale.delivered_edit_invalid"),
        ) from error
    except sale_manager.SaleAllocationError as error:
        raise ApiError(
            400, "invalid_sale_waybills", message(request, "sale.waybill_invalid")
        ) from error
    except ValueError as error:
        raise ApiError(400, "invalid_sale", message(request, "sale.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not process sales for order %s", order_id)
        raise ApiError(500, "database_error", message(request, "sale.save_failed")) from error


def _delete_sale(request, user_id, order_id, sale_id):
    try:
        deleted = sale_manager.delete_sale(user_id, order_id, sale_id)
    except sale_manager.OrderNotFound as error:
        raise ApiError(404, "order_not_found", message(request, "order.not_found")) from error
    except sale_manager.SaleInventoryError as error:
        raise ApiError(
            400,
            "insufficient_waybill_stock",
            message(request, "sale.insufficient_stock"),
        ) from error
    except sale_manager.SaleDeliveredError as error:
        raise ApiError(
            400,
            "sale_already_delivered",
            message(request, "sale.delivered_edit_invalid"),
        ) from error
    except sale_manager.SaleAllocationError as error:
        raise ApiError(
            400, "invalid_sale_waybills", message(request, "sale.waybill_invalid")
        ) from error
    except ValueError as error:
        raise ApiError(400, "invalid_sale", message(request, "sale.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not process sales for order %s", order_id)
        raise ApiError(500, "database_error", message(request, "sale.save_failed")) from error
    if not deleted:
        _error(request, 404, "sale_not_found", "sale.not_found")
    return json_response({"ok": True})


@router.get("/api/sales")
def list_all_sales(request: Request):
    user_id = require_user(request)[0]
    return json_response({"sales": _sales_result(request, user_id)})


@router.post("/api/sales")
async def create_global_sale(request: Request):
    return await _mutate_sale(request, require_user(request)[0])


@router.get("/api/orders/{order_id}/sales")
def list_order_sales(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    return json_response({"sales": _sales_result(request, user_id, parsed_id)})


@router.post("/api/orders/{order_id}/sales")
async def create_order_sale(request: Request, order_id: str):
    parsed_id = _parse_positive_path_id(request, order_id)
    return await _mutate_sale(request, require_user(request)[0], parsed_id)


@router.patch("/api/orders/{order_id}/sales/{sale_id}")
async def update_order_sale(request: Request, order_id: str, sale_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    return await _mutate_sale(
        request,
        require_user(request)[0],
        parsed_order_id,
        parsed_sale_id,
    )


@router.delete("/api/orders/{order_id}/sales/{sale_id}")
def delete_order_sale(request: Request, order_id: str, sale_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    return _delete_sale(
        request, require_user(request)[0], parsed_order_id, parsed_sale_id
    )


@router.patch("/api/sales/{sale_id}")
async def update_global_sale(request: Request, sale_id: str):
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    return await _mutate_sale(
        request, require_user(request)[0], None, parsed_sale_id
    )


@router.delete("/api/sales/{sale_id}")
def delete_global_sale(request: Request, sale_id: str):
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    return _delete_sale(request, require_user(request)[0], None, parsed_sale_id)


def _receipt_path_id(request, upload_id):
    if upload_id is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", upload_id):
        _not_found(request)
    return _parse_id(request, upload_id)


@router.get("/api/sales/{sale_id}/receipts")
@router.get("/api/sales/{sale_id}/receipts/{upload_id}")
def list_sale_receipts(request: Request, sale_id: str, upload_id: str | None = None):
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    _receipt_path_id(request, upload_id)
    user_id = require_user(request)[0]
    try:
        receipts = db_manager.list_sale_receipts(user_id, parsed_sale_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not process receipts for sale %s", parsed_sale_id)
        raise ApiError(
            500, "database_error", message(request, "receipt.save_failed")
        ) from error
    if receipts is None:
        _error(request, 404, "sale_not_found", "sale.not_found")
    return json_response(receipts)


@router.post("/api/sales/{sale_id}/receipts")
@router.post("/api/sales/{sale_id}/receipts/{upload_id}")
async def upload_sale_receipt(
    request: Request, sale_id: str, upload_id: str | None = None
):
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    _receipt_path_id(request, upload_id)
    user_id = require_user(request)[0]
    try:
        filename, content_type, content = (await read_uploads(request))[0]
        if Path(filename).suffix.lower() not in PDF_EXTENSIONS | set(IMAGE_MIME_TYPES):
            _error(request, 415, "invalid_receipt_type", "receipt.file_type")
        saved = db_manager.create_sale_receipt_upload(
            user_id, parsed_sale_id, filename, content_type, content
        )
        if saved is None:
            _error(request, 404, "sale_not_found", "sale.not_found")
        with _ANALYZING_RELATED_DOCUMENTS_LOCK:
            _ANALYZING_RECEIPTS.add(saved["id"])
        threading.Thread(
            target=_analyze_sale_receipt_upload,
            args=(user_id, saved["id"]),
            daemon=True,
        ).start()
    except db_manager.DatabaseError as error:
        logging.exception("Could not process receipts for sale %s", parsed_sale_id)
        raise ApiError(
            500, "database_error", message(request, "receipt.save_failed")
        ) from error
    return json_response({"upload": saved}, 202)


@router.patch("/api/sales/{sale_id}/receipts/{upload_id}")
async def confirm_sale_receipt(request: Request, sale_id: str, upload_id: str):
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    parsed_upload_id = _receipt_path_id(request, upload_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    required = {"receipt_date", "amount", "currency", "payer", "payee"}
    if fields.keys() != required:
        _error(request, 400, "invalid_receipt", "receipt.invalid")
    try:
        receipt = receipt_manager.validate_receipt_fields(fields)
    except receipt_manager.ReceiptAnalysisError as error:
        raise ApiError(422, "invalid_receipt", str(error)) from error
    try:
        receipt_id = db_manager.confirm_sale_receipt(
            user_id, parsed_sale_id, parsed_upload_id, receipt
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not process receipts for sale %s", parsed_sale_id)
        raise ApiError(
            500, "database_error", message(request, "receipt.save_failed")
        ) from error
    if receipt_id is None:
        _error(request, 404, "receipt_upload_not_found", "receipt.not_found")
    return json_response({"receipt": {"id": receipt_id, **receipt}})


@router.delete("/api/sales/{sale_id}/receipts/{upload_id}")
def delete_sale_receipt_upload(request: Request, sale_id: str, upload_id: str):
    return _delete_financial_upload(request, "receipts", sale_id, upload_id)


def _order_payment_path_id(request, upload_id):
    if upload_id is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", upload_id):
        _not_found(request)
    return _parse_id(request, upload_id)


@router.get("/api/orders/{order_id}/payments")
@router.get("/api/orders/{order_id}/payments/{upload_id}")
def list_order_payments(
    request: Request, order_id: str, upload_id: str | None = None
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    _order_payment_path_id(request, upload_id)
    user_id = require_user(request)[0]
    try:
        payments = db_manager.list_order_payments(user_id, parsed_order_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not process payments for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "payment.save_failed")
        ) from error
    if payments is None:
        _error(request, 404, "order_not_found", "order.not_found")
    return json_response(payments)


@router.post("/api/orders/{order_id}/payments")
@router.post("/api/orders/{order_id}/payments/{upload_id}")
async def upload_order_payment(
    request: Request, order_id: str, upload_id: str | None = None
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    _order_payment_path_id(request, upload_id)
    user_id = require_user(request)[0]
    try:
        filename, content_type, content = (await read_uploads(request))[0]
        if Path(filename).suffix.lower() not in PDF_EXTENSIONS | set(IMAGE_MIME_TYPES):
            _error(request, 415, "invalid_payment_type", "payment.file_type")
        saved = db_manager.create_order_payment_upload(
            user_id, parsed_order_id, filename, content_type, content
        )
        if saved is None:
            _error(request, 404, "order_not_found", "order.not_found")
        threading.Thread(
            target=_analyze_order_payment_upload,
            args=(user_id, saved["id"]),
            daemon=True,
        ).start()
    except db_manager.DatabaseError as error:
        logging.exception("Could not process payments for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "payment.save_failed")
        ) from error
    return json_response({"upload": saved}, 202)


@router.patch("/api/orders/{order_id}/payments/{upload_id}")
async def confirm_order_payment(request: Request, order_id: str, upload_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_upload_id = _order_payment_path_id(request, upload_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    try:
        orders = db_manager.list_orders(user_id, parsed_order_id)
        if not orders:
            _error(request, 404, "order_not_found", "order.not_found")
        exchange_rate = orders[0]["pricing_inputs"].get("fx_cny_per_usd")
        payment = receipt_manager.validate_receipt_fields(
            fields,
            default_exchange_rate=exchange_rate,
            include_exchange_rate=True,
        )
    except (KeyError, receipt_manager.ReceiptAnalysisError) as error:
        raise ApiError(422, "invalid_payment", message(request, "payment.invalid")) from error
    try:
        payment_id = db_manager.confirm_order_payment(
            user_id, parsed_order_id, parsed_upload_id, payment
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not process payments for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "payment.save_failed")
        ) from error
    if payment_id is None:
        _error(request, 404, "payment_upload_not_found", "payment.not_found")
    return json_response({"payment": {"id": payment_id, **payment}})


@router.delete("/api/orders/{order_id}/payments/{upload_id}")
def delete_order_payment_upload(request: Request, order_id: str, upload_id: str):
    return _delete_financial_upload(request, "payments", order_id, upload_id)


def _delete_financial_upload(request, kind, parent_id, upload_id):
    parsed_parent_id = _parse_positive_path_id(request, parent_id)
    parsed_upload_id = _parse_id(request, upload_id, allow_zero=True)
    user_id = require_user(request)[0]
    try:
        discarded = db_manager.discard_financial_upload(
            kind, user_id, parsed_parent_id, parsed_upload_id
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not discard %s upload %s", kind, parsed_upload_id)
        raise ApiError(
            500, "database_error", message(request, "request.delete_failed")
        ) from error
    if not discarded:
        _error(request, 404, "file_not_found", "request.file_not_found")
    return json_response({"ok": True})


@router.get("/api/orders/{order_id}/documents")
async def list_order_documents(request: Request, order_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    try:
        orders = db_manager.list_orders(user_id, parsed_order_id)
        if not orders:
            _error(request, 404, "order_not_found", "order.not_found")
        documents = db_manager.list_order_documents(user_id, parsed_order_id)
        related_documents = db_manager.list_order_related_documents(
            user_id, parsed_order_id
        )
        sales = sale_manager.list_sales(user_id, parsed_order_id)
        waybills = db_manager.list_waybills(user_id, parsed_order_id)
        transfers = db_manager.list_goods_transfers(user_id, parsed_order_id)
        invoices = db_manager.list_sale_invoices(user_id, parsed_order_id)
        goods_transfer.add_container_contract_amounts(orders[0], waybills, sales)
        _queue_pending_document_analysis(
            user_id, parsed_order_id, related_documents, locale(request)
        )
    except (db_manager.DatabaseError, json.JSONDecodeError):
        logging.exception("Could not read documents for order %s", parsed_order_id)
        _error(request, 500, "database_error", "request.database_read_error")
    return json_response({
        "documents": documents,
        "related_documents": related_documents,
        "sales": sales,
        "waybills": waybills,
        "goods_transfers": transfers,
        "sale_invoices": invoices,
        "has_intermediary": bool(orders[0].get("intermediary_id")),
    })


@router.post("/api/orders/{order_id}/documents/purchase_contract")
def generate_purchase_contract(request: Request, order_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    user_id, username = require_user(request)
    try:
        orders = db_manager.list_orders(user_id, parsed_order_id)
        if not orders:
            _error(request, 404, "order_not_found", "order.not_found")
        existing_documents = {
            item["document_type"]
            for item in db_manager.list_order_documents(user_id, parsed_order_id)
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
                _error(request, 404, "user_not_found", "profile.not_found")
            waybill_unit = db_manager.get_latest_waybill_pack_unit(
                user_id, parsed_order_id
            )
            contract_order = {
                **orders[0],
                "package_unit": (
                    waybill_unit if waybill_unit and waybill_unit.strip()
                    else orders[0].get("package_unit")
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
                    f"{document_type.replace('_', '-')}-{parsed_order_id}.pdf",
                    "application/pdf",
                    purchase_contract.build_contract_pdf(
                        contract_order, username, profile, party_role
                    ),
                ))
            db_manager.create_order_documents(user_id, parsed_order_id, generated)
        documents = [
            item
            for item in db_manager.list_order_documents(user_id, parsed_order_id)
            if item["document_type"] in contract_types
        ]
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception(
            "Could not store purchase contract for order %s", parsed_order_id
        )
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    except purchase_contract.ContractGenerationError as error:
        logging.exception(
            "Could not generate purchase contract for order %s", parsed_order_id
        )
        raise ApiError(
            500, "contract_failed", message(request, "order.contract_failed")
        ) from error
    return json_response(
        {
            "documents": documents,
            "document": documents[0] if documents else None,
        },
        201 if missing_types else 200,
    )


@router.get("/api/orders/{order_id}/documents/{document_type}/content")
def download_order_document(request: Request, order_id: str, document_type: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    if not re.fullmatch(r"[a-z_]+", document_type):
        _not_found(request)
    user_id = require_user(request)[0]
    try:
        document = db_manager.get_order_document(
            user_id, parsed_order_id, document_type
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not read document for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    if document is None:
        _error(request, 404, "document_not_found", "order.document_not_found")
    filename, content_type, content = document
    return file_response(content, content_type, filename)


@router.post("/api/orders/{order_id}/documents/related_documents")
async def upload_related_documents(request: Request, order_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    user_id = require_user(request)[0]
    try:
        if not db_manager.list_orders(user_id, parsed_order_id):
            _error(request, 404, "order_not_found", "order.not_found")
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception(
            "Could not read order %s for document upload", parsed_order_id
        )
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    uploaded_files = await read_uploads(request)
    for filename, _content_type, _content in uploaded_files:
        extension = Path(filename).suffix.lower()
        if (
            extension not in PDF_EXTENSIONS
            and extension not in IMAGE_MIME_TYPES
            and extension not in EXCEL_EXTENSIONS
        ):
            _error(request, 415, "invalid_document_type", "order.document.file_type")
    documents = []
    try:
        for filename, content_type, content in uploaded_files:
            documents.append(db_manager.create_order_related_document(
                user_id,
                parsed_order_id,
                filename,
                content_type,
                content,
                None,
            ))
    except db_manager.DatabaseError as error:
        logging.exception(
            "Could not save related document for order %s", parsed_order_id
        )
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    try:
        _queue_pending_document_analysis(
            user_id, parsed_order_id, documents, locale(request)
        )
    except db_manager.DatabaseError as error:
        logging.exception(
            "Could not queue document analysis for order %s", parsed_order_id
        )
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    return json_response({"documents": documents}, 201)


@router.get("/api/orders/{order_id}/related-documents/{document_id}")
def list_related_documents(request: Request, order_id: str, document_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    _parse_id(request, document_id)
    user_id = require_user(request)[0]
    try:
        documents = db_manager.list_order_related_documents(user_id, parsed_order_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not read related documents for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    return json_response({"documents": documents})


@router.get("/api/orders/{order_id}/related-documents/{document_id}/content")
def download_related_document(request: Request, order_id: str, document_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_document_id = _parse_id(request, document_id)
    user_id = require_user(request)[0]
    try:
        document = db_manager.get_order_related_document(
            user_id, parsed_order_id, parsed_document_id
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not read related document %s", parsed_document_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    if document is None:
        _error(request, 404, "document_not_found", "order.document_not_found")
    filename, content_type, content = document
    return file_response(content, content_type, filename)


@router.post("/api/orders/{order_id}/related-documents/{document_id}/analysis")
async def retry_related_analysis(request: Request, order_id: str, document_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_document_id = _parse_positive_path_id(request, document_id)
    user_id = require_user(request)[0]
    try:
        with _ANALYZING_RELATED_DOCUMENTS_LOCK:
            result = db_manager.retry_order_related_analysis(
                parsed_document_id, user_id, parsed_order_id
            )
        if result == "pending":
            _queue_pending_document_analysis(
                user_id,
                parsed_order_id,
                [{"id": parsed_document_id, "analysis_status": "pending"}],
                locale(request),
            )
    except db_manager.DatabaseError as error:
        logging.exception(
            "Could not retry analysis for document %s", parsed_document_id
        )
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    if result == "not_found":
        _error(request, 404, "document_not_found", "order.document_not_found")
    if result == "not_failed":
        _error(
            request,
            409,
            "analysis_not_failed",
            "order.document.retry_unavailable",
        )
    return json_response({"ok": True}, 202)


@router.patch("/api/orders/{order_id}/related-documents/{document_id}")
async def save_related_document_review(
    request: Request, order_id: str, document_id: str
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_document_id = _parse_id(request, document_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    if fields.keys() != {"summary"}:
        _error(request, 400, "invalid_fields", "request.invalid_form_content")
    try:
        updated = db_manager.confirm_order_related_review(
            parsed_document_id,
            user_id,
            parsed_order_id,
            fields["summary"],
        )
    except db_manager.WaybillBindingError as error:
        raise ApiError(
            409, str(error), message(request, f"waybill.{error}")
        ) from error
    except json.JSONDecodeError as error:
        logging.exception("Invalid analysis for document %s", parsed_document_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    except ValueError as error:
        raise ApiError(400, "invalid_fields", message(request, "request.invalid_form_content")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not save document review %s", parsed_document_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    if not updated:
        _error(request, 404, "document_not_found", "order.document_not_found")
    return json_response({"ok": True})


@router.delete("/api/orders/{order_id}/related-documents/{document_id}")
def delete_related_document(request: Request, order_id: str, document_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_document_id = _parse_id(request, document_id)
    user_id = require_user(request)[0]
    try:
        deleted = db_manager.delete_order_related_document(
            user_id, parsed_order_id, parsed_document_id
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not delete related document %s", parsed_document_id)
        raise ApiError(
            500, "database_error", message(request, "request.delete_failed")
        ) from error
    if not deleted:
        _error(request, 404, "document_not_found", "order.document_not_found")
    return json_response({"ok": True})


def _save_waybill(request, user_id, order_id, fields, document_id=None, number=None):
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
    except db_manager.WaybillBindingError as error:
        raise ApiError(
            409, str(error), message(request, f"waybill.{error}")
        ) from error
    except ValueError as error:
        raise ApiError(400, "invalid_waybill", message(request, "waybill.invalid")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not save waybill for order %s", order_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    if waybill is None:
        _error(request, 404, "document_not_found", "order.document_not_found")
    return json_response({"waybill": waybill})


@router.patch("/api/orders/{order_id}/waybills/{number:path}")
async def update_waybill(request: Request, order_id: str, number: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    number = _waybill_number(request)
    user_id = require_user(request)[0]
    fields = await _json(request)
    return _save_waybill(
        request, user_id, parsed_order_id, fields, number=number
    )


@router.delete("/api/orders/{order_id}/waybills/{number:path}")
def delete_waybill(request: Request, order_id: str, number: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    number = _waybill_number(request)
    user_id = require_user(request)[0]
    try:
        deleted = db_manager.delete_waybill(
            user_id, parsed_order_id, number
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not delete waybill for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "request.delete_failed")
        ) from error
    if deleted is None:
        _error(request, 404, "waybill_not_found", "waybill.not_found")
    if not deleted:
        _error(request, 409, "waybill_in_use", "waybill.in_use")
    return json_response({"ok": True})


@router.patch("/api/orders/{order_id}/related-documents/{document_id}/waybill")
async def update_document_waybill(
    request: Request, order_id: str, document_id: str
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_document_id = _parse_id(request, document_id)
    user_id = require_user(request)[0]
    fields = await _json(request)
    return _save_waybill(
        request, user_id, parsed_order_id, fields, document_id=parsed_document_id
    )


@router.post("/api/orders/{order_id}/waybills/{number:path}/invoices")
@router.post("/api/orders/{order_id}/waybills/{number:path}/packing-lists")
def generate_waybill_document(request: Request, order_id: str, number: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    user_id, username = require_user(request)
    path = request.url.path
    document_type = "invoices" if path.endswith("/invoices") else "packing-lists"
    number = _waybill_number(request, f"/{document_type}")
    try:
        orders = db_manager.list_orders(user_id, parsed_order_id)
        waybill = next(
            (
                item
                for item in db_manager.list_waybills(user_id, parsed_order_id)
                if item["BL_NUMBER"] == number
            ),
            None,
        )
        if not orders or waybill is None:
            _error(request, 404, "waybill_not_found", "waybill.not_found")
        profile = db_manager.get_user_profile(user_id)
        if profile is None:
            _error(request, 404, "user_not_found", "profile.not_found")
        order = orders[0]
        roles = (
            ("supplier_intermediary", "intermediary_user")
            if order.get("intermediary_id")
            else ("direct",)
        )
        safe_number = re.sub(r"[^A-Za-z0-9._-]+", "-", number).strip(".-")[:60] or "waybill"
        is_invoice = document_type == "invoices"
        category = "commercial_invoice" if is_invoice else "packing_list"
        prefix = "invoice" if is_invoice else "packing-list"
        generate = (
            import_invoice.build_invoice_pdf
            if is_invoice
            else import_packinglist.build_packinglist_pdf
        )
        documents = [
            (
                f"{prefix}-{parsed_order_id}-{safe_number}-{role.replace('_', '-')}.pdf",
                generate(order, waybill, username, profile, role),
            )
            for role in roles
        ]
        if not db_manager.create_waybill_generated_documents(
            user_id, parsed_order_id, number, documents, category
        ):
            _error(request, 404, "waybill_not_found", "waybill.not_found")
    except import_invoice.InvalidInvoiceWeight as error:
        raise ApiError(
            400,
            "invalid_invoice_weight",
            message(request, "waybill.invoice_weight_invalid"),
        ) from error
    except import_invoice.InvoiceGenerationError as error:
        logging.exception("Could not generate invoice for order %s", parsed_order_id)
        raise ApiError(
            500, "invoice_failed", message(request, "waybill.invoice_failed")
        ) from error
    except import_packinglist.InvalidPackingListWeight as error:
        raise ApiError(
            400,
            "invalid_packing_list_weight",
            message(request, "waybill.packing_weight_invalid"),
        ) from error
    except import_packinglist.PackingListGenerationError as error:
        logging.exception("Could not generate packing list for order %s", parsed_order_id)
        raise ApiError(
            500, "packing_list_failed", message(request, "waybill.packing_failed")
        ) from error
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception("Could not save invoice for order %s", parsed_order_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_write_error")
        ) from error
    return json_response({"ok": True}, 201)


@router.post("/api/orders/{order_id}/waybills/{number:path}/sale-invoices")
async def create_sale_invoice(request: Request, order_id: str, number: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    number = _waybill_number(request, "/sale-invoices")
    user_id = require_user(request)[0]
    fields = await _json(request, array_fields=("containers",))
    try:
        invoice_id = sale_invoice.create_invoice(
            user_id, parsed_order_id, number, fields
        )
    except sale_invoice.SaleInvoiceError as error:
        key = (
            "sale_invoice.already_invoiced"
            if str(error) == "Container already invoiced"
            else "sale_invoice.invalid"
        )
        raise ApiError(400, "invalid_sale_invoice", message(request, key)) from error
    except sale_invoice.SaleInvoiceTemplateError as error:
        logging.exception("Could not render sales invoice for order %s", parsed_order_id)
        raise ApiError(
            500, "sale_invoice_template_failed", message(request, "sale_invoice.failed")
        ) from error
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception("Could not save sales invoice for order %s", parsed_order_id)
        raise ApiError(
            500, "sale_invoice_save_failed", message(request, "sale_invoice.failed")
        ) from error
    return json_response({"invoice_id": invoice_id}, 201)


@router.get("/api/orders/{order_id}/sale-invoices/{invoice_id}/invoice")
@router.get("/api/orders/{order_id}/sale-invoices/{invoice_id}/packing-list")
def get_sale_invoice_file(
    request: Request, order_id: str, invoice_id: str
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_invoice_id = _parse_positive_path_id(request, invoice_id)
    kind = request.url.path.rsplit("/", 1)[-1]
    user_id = require_user(request)[0]
    try:
        result = db_manager.get_sale_invoice_file(
            user_id, parsed_order_id, parsed_invoice_id, "invoice" if kind == "invoice" else "packing-list"
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not read sales invoice %s", parsed_invoice_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    if result is None:
        _error(request, 404, "invoice_not_found", "sale_invoice.not_found")
    number, pdf = result
    filename = f"{number}.pdf" if kind == "invoice" else f"{number}-packing-list.pdf"
    return file_response(pdf, "application/pdf", filename)


@router.delete("/api/orders/{order_id}/sale-invoices/{invoice_id}")
def delete_sale_invoice(request: Request, order_id: str, invoice_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_invoice_id = _parse_positive_path_id(request, invoice_id)
    user_id = require_user(request)[0]
    try:
        deleted = db_manager.delete_sale_invoice(
            user_id, parsed_order_id, parsed_invoice_id
        )
    except db_manager.DatabaseError as error:
        logging.exception("Could not delete sales invoice %s", parsed_invoice_id)
        raise ApiError(
            500, "database_error", message(request, "sale_invoice.delete_failed")
        ) from error
    if not deleted:
        _error(request, 404, "invoice_not_found", "sale_invoice.not_found")
    return json_response({"ok": True})


@router.get("/api/orders/{order_id}/sales/{sale_id}/contract")
def generate_sale_contract(request: Request, order_id: str, sale_id: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_sale_id = _parse_positive_path_id(request, sale_id)
    user_id = require_user(request)[0]
    try:
        sales = sale_manager.list_sales(user_id, parsed_order_id)
        sale = next((item for item in sales if item["id"] == parsed_sale_id), None)
        if sale is None:
            _error(request, 404, "sale_not_found", "sale.not_found")
        orders = db_manager.list_orders(user_id, parsed_order_id)
        if not orders:
            _error(request, 404, "order_not_found", "order.not_found")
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
    except sale_manager.OrderNotFound as error:
        raise ApiError(404, "order_not_found", message(request, "order.not_found")) from error
    except domestic_sale_contract.SaleContractExchangeRateError as error:
        raise ApiError(400, "exchange_rate_required", message(request, "sale.fx_required")) from error
    except domestic_sale_contract.SaleContractGenerationError as error:
        logging.exception("Could not generate sales contract for sale %s", parsed_sale_id)
        raise ApiError(
            500, "contract_failed", message(request, "order.contract_failed")
        ) from error
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception("Could not read sales contract data for sale %s", parsed_sale_id)
        raise ApiError(
            500, "database_error", message(request, "request.database_read_error")
        ) from error
    return file_response(
        pdf, "application/pdf", f"sales-contract-{parsed_sale_id}.pdf"
    )


@router.post("/api/orders/{order_id}/waybills/{number:path}/goods-transfers")
async def create_goods_transfer(request: Request, order_id: str, number: str):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    number = _waybill_number(request, "/goods-transfers")
    user_id = require_user(request)[0]
    fields = await _json(request, array_fields=("containers",))
    try:
        document_id = goods_transfer.create_transfer(
            user_id, parsed_order_id, number, fields
        )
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
        raise ApiError(
            400,
            "invalid_transfer",
            message(request, messages.get(str(error), "transfer.invalid")),
        ) from error
    except goods_transfer.TransferTemplateError as error:
        logging.exception(
            "Could not render goods transfer notice for order %s", parsed_order_id
        )
        raise ApiError(
            500, "transfer_template_failed", message(request, "transfer.failed")
        ) from error
    except (db_manager.DatabaseError, json.JSONDecodeError) as error:
        logging.exception(
            "Could not save goods transfer for order %s", parsed_order_id
        )
        raise ApiError(
            500, "transfer_save_failed", message(request, "transfer.failed")
        ) from error
    return json_response({"document_id": document_id}, 201)


@router.get("/api/orders/{order_id}/goods-transfers/{transfer_id}/approve")
@router.post("/api/orders/{order_id}/goods-transfers/{transfer_id}/approve")
def approve_goods_transfer(
    request: Request, order_id: str, transfer_id: str
):
    parsed_order_id = _parse_positive_path_id(request, order_id)
    parsed_transfer_id = _parse_positive_path_id(request, transfer_id)
    user_id = require_user(request)[0]
    commit = request.method == "POST"
    try:
        result = goods_transfer.approve_transfer(
            user_id, parsed_order_id, parsed_transfer_id, commit=commit
        )
        if result is None:
            _error(request, 404, "transfer_not_found", "transfer.not_found")
        return json_response({"approval": result})
    except goods_transfer.TransferApprovalError as error:
        raise ApiError(
            400,
            "transfer_approval_insufficient",
            message(request, "transfer.approval_insufficient", error=str(error)),
        ) from error
    except (ValueError, ArithmeticError, db_manager.DatabaseError) as error:
        logging.exception(
            "Could not approve goods transfer %s", parsed_transfer_id
        )
        raise ApiError(
            500, "transfer_approval_failed", message(request, "transfer.approval_failed")
        ) from error
