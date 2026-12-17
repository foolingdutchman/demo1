"""Mail and attachment endpoints."""

import logging
import re
import sqlite3
import threading

from fastapi import APIRouter, Request

from business_managers import mail_attachments, mail_manager
import db_manager
from fastapi_app.common import ApiError, file_response, json_response, message, read_json, require_user


router = APIRouter()


def _id(request, value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ApiError(404, "not_found", message(request, "request.page_not_found"))
    return int(value)


def _attachment_error(request, error):
    keys = {
        "mail_key_required": "mail.key_required",
        "analysis_changed": "mail.analysis_changed",
        "analysis_unavailable": "mail.analysis_unavailable",
        "bl_number_conflict": "mail.bl_number_conflict",
        "missing_bl_number": "mail.missing_bl_number",
        "bl_number_mismatch": "mail.bl_number_mismatch",
    }
    return ApiError(
        404 if str(error) == "not_found" else 409,
        str(error),
        message(request, keys.get(str(error), "mail.process_failed")),
    )


@router.post("/api/mail-verification")
@router.post("/api/mail-verification/confirm")
async def verification(request: Request):
    user_id = require_user(request)[0]
    confirm = request.url.path.endswith("/confirm")
    field = "code" if confirm else "mail_address"
    fields = await read_json(request)
    if fields.keys() != {field}:
        raise ApiError(400, "invalid_mail_request", message(request, "profile.invalid"))
    try:
        if confirm:
            mail_manager.confirm_verification(user_id, fields[field])
        else:
            mail_manager.request_verification(user_id, fields[field])
    except mail_manager.MailError as error:
        raise ApiError(error.status, error.code, message(request, error.message_key)) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not process email verification")
        raise ApiError(500, "database_error", message(request, "profile.save_failed")) from error
    return json_response({"ok": True})


@router.post("/api/mail-reading-key")
@router.post("/api/mail-reading-key/reveal")
async def reading_key(request: Request):
    user_id = require_user(request)[0]
    reveal = request.url.path.endswith("/reveal")
    fields = await read_json(request)
    if fields.keys() != ({"code"} if reveal else set()):
        raise ApiError(400, "invalid_mail_request", message(request, "profile.invalid"))
    try:
        if reveal:
            return json_response({"mail_read_key": mail_manager.confirm_key_view(user_id, fields["code"])})
        mail_manager.request_key_view(user_id)
    except mail_manager.MailError as error:
        raise ApiError(error.status, error.code, message(request, error.message_key)) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not verify mail reading key access")
        raise ApiError(500, "database_error", message(request, "profile.save_failed")) from error
    return json_response({"ok": True})


@router.get("/api/mail")
def list_mail(request: Request):
    user_id = require_user(request)[0]
    try:
        return json_response({"emails": mail_manager.list_emails(user_id)})
    except db_manager.DatabaseError as error:
        logging.exception("Could not read email")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error


@router.get("/api/mail/{email_id}")
def get_mail(request: Request, email_id: str):
    email_id = _id(request, email_id)
    user_id = require_user(request)[0]
    try:
        email = mail_manager.get_email(user_id, email_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not read email")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    if email is None:
        raise ApiError(404, "mail_not_found", message(request, "mail.not_found"))
    return json_response({"email": email})


@router.get("/api/mail/{email_id}/attachments/{attachment_id}")
def get_attachment(request: Request, email_id: str, attachment_id: str):
    email_id = _id(request, email_id)
    attachment_id = _id(request, attachment_id)
    user_id = require_user(request)[0]
    try:
        attachment = mail_manager.get_attachment(user_id, email_id, attachment_id)
    except db_manager.DatabaseError as error:
        logging.exception("Could not read email")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    if attachment is None:
        raise ApiError(404, "mail_not_found", message(request, "mail.not_found"))
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", attachment[0] or "").strip(".")[:120] or "attachment"
    return file_response(attachment[1], "application/octet-stream", filename)


@router.get("/api/mail/{email_id}/attachments/{attachment_id}/analysis")
@router.post("/api/mail/{email_id}/attachments/{attachment_id}/analysis")
async def attachment_analysis(request: Request, email_id: str, attachment_id: str):
    email_id = _id(request, email_id)
    attachment_id = _id(request, attachment_id)
    user_id = require_user(request)[0]
    save = request.method == "POST"
    fields = await read_json(request, object_fields=("fields", "warehouse_receipt"), max_bytes=1024 * 1024) if save else None
    try:
        if save:
            if set(fields) != {"revision", "fields", "warehouse_receipt"}:
                raise ValueError("Invalid analysis fields")
            mail_attachments.save_analysis(
                user_id, email_id, attachment_id, fields["revision"],
                fields["fields"], fields["warehouse_receipt"] or None,
            )
            return json_response({"ok": True})
        return json_response({"analysis": mail_attachments.get_analysis(user_id, email_id, attachment_id)})
    except mail_attachments.AttachmentError as error:
        raise _attachment_error(request, error) from error
    except ValueError as error:
        raise ApiError(400, "invalid_mail_analysis", message(request, "mail.analysis_invalid")) from error
    except sqlite3.Error as error:
        logging.exception("Could not access email attachment analysis")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error


@router.post("/api/mail/{email_id}/attachments/{attachment_id}/{action}")
async def update_attachment(request: Request, email_id: str, attachment_id: str, action: str):
    if action not in {"retry", "associate"}:
        raise ApiError(404, "not_found", message(request, "request.page_not_found"))
    email_id = _id(request, email_id)
    attachment_id = _id(request, attachment_id)
    user_id = require_user(request)[0]
    fields = await read_json(request)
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
                    or int(order_id) >= 2**63 or (number is not None and not number.strip())):
                raise ValueError("Invalid association")
            mail_attachments.associate(
                user_id, email_id, attachment_id, int(order_id),
                number.strip() if number is not None else None,
            )
    except mail_attachments.AttachmentError as error:
        raise _attachment_error(request, error) from error
    except (ValueError, OverflowError) as error:
        raise ApiError(400, "invalid_mail_request", message(request, "mail.process_failed")) from error
    except db_manager.DatabaseError as error:
        logging.exception("Could not update email attachment")
        raise ApiError(500, "database_error", message(request, "mail.process_failed")) from error
    return json_response({"ok": True})
