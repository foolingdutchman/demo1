"""Native routes for uploads, user settings, accounts and cotton quotations."""

from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import Response
from fastapi.routing import APIRoute

import auth_manager
import api_server
import db_manager
from business_managers import account_manager, quotation_manager
from docs_analysis import ai_analysis, image_analysis
from docs_analysis.excel_analysis import ExcelAnalysisError
from docs_analysis.pdf_analysis import PDF_EXTENSIONS
from fastapi_app.common import ApiError, json_response, locale, message, read_json, read_uploads, require_user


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


def _error(request, status, code, key):
    raise ApiError(status, code, message(request, key))


def _upload_id(value):
    return int(value) if value.isdigit() else None


@router.get("/api/uploads")
def list_uploads(request: Request):
    user_id = require_user(request)[0]
    try:
        uploads = db_manager.list_uploads(user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not list uploaded files")
        _error(request, 500, "database_error", "request.database_read_error")
    return json_response({"uploads": [
        {"id": row[0], "filename": row[1], "content_type": row[2],
         "size_bytes": row[3], "uploaded_at": row[4]}
        for row in uploads
    ]})


@router.post("/api/uploads")
async def upload_file(request: Request):
    user_id = require_user(request)[0]
    filename, content_type, content = (await read_uploads(request))[0]
    try:
        upload_id, uploaded_at = db_manager.create_upload(user_id, filename, content_type, content)
    except db_manager.DatabaseError:
        logging.exception("Could not save uploaded file")
        _error(request, 500, "database_error", "upload.database_failed")
    return json_response({"upload": {
        "id": upload_id, "filename": filename, "content_type": content_type,
        "size_bytes": len(content), "uploaded_at": uploaded_at,
    }}, 201)


@router.get("/api/uploads/{upload_id}/content")
def upload_content(request: Request, upload_id: str):
    user_id = require_user(request)[0]
    parsed_id = _upload_id(upload_id)
    if parsed_id is None:
        _error(request, 404, "not_found", "request.file_not_found")
    try:
        upload = db_manager.get_upload_content(parsed_id, user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not read uploaded file")
        _error(request, 500, "database_error", "request.database_read_error")
    if upload is None:
        _error(request, 404, "file_not_found", "request.file_not_found")
    filename, stored_content_type, content = upload
    extension = Path(filename).suffix.lower()
    content_type = (
        "application/pdf" if extension in PDF_EXTENSIONS
        else image_analysis.IMAGE_MIME_TYPES.get(extension, stored_content_type)
    )
    download = request.query_params.getlist("download") == ["1"]
    disposition = "inline" if not download and (
        extension in PDF_EXTENSIONS or extension in image_analysis.IMAGE_MIME_TYPES
    ) else "attachment"
    return Response(bytes(content), headers={
        "Content-Type": content_type,
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/api/uploads/{upload_id}")
def upload_details(request: Request, upload_id: str):
    user_id = require_user(request)[0]
    parsed_id = _upload_id(upload_id)
    if parsed_id is None:
        _error(request, 404, "not_found", "request.file_not_found")
    try:
        upload = db_manager.get_upload_details(parsed_id, user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not read uploaded file metadata")
        _error(request, 500, "database_error", "request.database_read_error")
    if upload is None:
        _error(request, 404, "file_not_found", "request.file_not_found")
    filename, content_type, size, uploaded_at, content, ai_text, ai_model, ai_time = upload
    language = locale(request)
    analysis = api_server.build_analysis(filename, content, language) if request.query_params.getlist("analyze") == ["1"] else None
    imported = None
    if analysis is not None and analysis.get("type") == "excel":
        try:
            imported = db_manager.import_uploaded_cotton_quotations(parsed_id, filename, bytes(content))
        except (ExcelAnalysisError, db_manager.DatabaseError):
            logging.exception("Could not import cotton quotations from upload %s", parsed_id)
            _error(request, 500, "cotton_quotation_import_failed", "market.cotton_import_failed")
    return json_response({
        "upload": {"id": parsed_id, "filename": filename, "content_type": content_type,
                   "size_bytes": size, "uploaded_at": uploaded_at},
        "preview": api_server.build_preview(filename, parsed_id, content, language),
        "analysis": analysis,
        "cotton_quotation_import": imported,
        "ai_analysis": {"type": "ai", "text": ai_text, "model": ai_model,
                        "analyzed_at": ai_time} if ai_text is not None else None,
    })


@router.post("/api/uploads/{upload_id}/ai-analysis")
def analyze_upload(request: Request, upload_id: str):
    parsed_id = _upload_id(upload_id)
    if parsed_id is None:
        _error(request, 404, "not_found", "request.page_not_found")
    user_id = require_user(request)[0]
    if not ai_analysis.AI_API_KEY or not ai_analysis.AI_MODEL:
        _error(request, 503, "ai.not_configured", "ai.not_configured")
    try:
        upload = db_manager.get_upload_for_ai(parsed_id, user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not read uploaded file for AI analysis")
        _error(request, 500, "database_error", "request.database_read_error")
    if upload is None:
        _error(request, 404, "file_not_found", "request.file_not_found")
    filename, content = upload
    try:
        messages = ai_analysis.build_ai_messages(filename, bytes(content), locale(request))
        result = ai_analysis.request_ai_completion(messages)
    except ai_analysis.AIAnalysisInputError as error:
        raise ApiError(error.status, error.code, str(error)) from error
    except ai_analysis.AIProviderError as error:
        raise ApiError(error.status, error.code, message(request, error.code)) from error
    analyzed_at = datetime.now(timezone.utc).isoformat()
    try:
        affected = db_manager.save_ai_analysis(parsed_id, user_id, result, ai_analysis.AI_MODEL, analyzed_at)
    except db_manager.DatabaseError:
        logging.exception("Could not save AI analysis")
        _error(request, 500, "database_error", "request.database_write_error")
    if affected != 1:
        _error(request, 404, "file_not_found", "request.file_not_found")
    return json_response({"analysis": {
        "type": "ai", "text": result, "model": ai_analysis.AI_MODEL, "analyzed_at": analyzed_at,
    }})


@router.delete("/api/uploads/{upload_id}")
def delete_upload(request: Request, upload_id: str):
    parsed_id = _upload_id(upload_id)
    if parsed_id is None:
        _error(request, 404, "not_found", "request.file_not_found")
    user_id = require_user(request)[0]
    try:
        affected = db_manager.delete_upload(parsed_id, user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not delete uploaded file")
        _error(request, 500, "database_error", "request.delete_failed")
    if affected == 0:
        _error(request, 404, "file_not_found", "request.file_not_found")
    return json_response({"ok": True})


@router.get("/api/uploads/{path:path}")
def unknown_upload_get(request: Request, path: str):
    require_user(request)
    _error(request, 404, "not_found", "request.file_not_found")


@router.get("/api/user-profile")
def user_profile(request: Request):
    user_id = require_user(request)[0]
    try:
        profile = db_manager.get_user_profile(user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not read user profile %s", user_id)
        _error(request, 500, "database_error", "request.database_read_error")
    if profile is None:
        _error(request, 404, "user_not_found", "profile.not_found")
    return json_response({"profile": profile})


@router.patch("/api/user-profile")
async def update_user_profile(request: Request):
    user_id = require_user(request)[0]
    fields = await read_json(request)
    expected = {"company_name", "company_address", "foreign_bank_account", "cny_bank_account"}
    optional = {"company_name_zh", "company_address_zh", "mail_address"}
    if (not (expected <= fields.keys() or fields.keys() == {"mail_address"})
            or fields.keys() - expected - optional
            or any(len(value) > 2000 for value in fields.values())):
        _error(request, 400, "invalid_profile", "profile.invalid")
    values = {key: value.strip() or None for key, value in fields.items()}
    if values.get("mail_address"):
        _error(request, 400, "mail_verification_required", "mail.verification_required")
    try:
        updated = db_manager.update_user_profile(user_id, values)
    except (ValueError, db_manager.DatabaseError):
        logging.exception("Could not update user profile %s", user_id)
        _error(request, 500, "database_error", "profile.save_failed")
    if not updated:
        _error(request, 404, "user_not_found", "profile.not_found")
    return json_response({"ok": True})


@router.patch("/api/user-password")
async def change_password(request: Request):
    user_id, username = require_user(request)[:2]
    fields = await read_json(request)
    try:
        auth_manager.change_password(user_id, username, fields)
    except auth_manager.AuthError as error:
        raise ApiError(error.status, error.code, message(request, error.message_key)) from error
    except db_manager.DatabaseError:
        logging.exception("Could not change password for user %s", user_id)
        _error(request, 500, "database_error", "profile.password_save_failed")
    return json_response({"ok": True})


@router.get("/api/accounts")
def accounts(request: Request):
    user_id = require_user(request)[0]
    try:
        result = account_manager.list_accounts(user_id)
    except account_manager.DatabaseError:
        logging.exception("Could not read accounts")
        _error(request, 500, "database_error", "request.database_read_error")
    return json_response({"accounts": result})


@router.get("/api/cotton-quotations")
def cotton_quotations(request: Request):
    user_id = require_user(request)[0]
    try:
        sheets = db_manager.get_cotton_quotations(user_id)
    except db_manager.DatabaseError:
        logging.exception("Could not read cotton quotations")
        _error(request, 500, "database_error", "request.database_read_error")
    return json_response({"sheets": sheets})


@router.patch("/api/cotton-quotations/{row_number}")
async def update_cotton_quotation(request: Request, row_number: str):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", row_number) or int(row_number) >= 2 ** 63:
        _error(request, 404, "not_found", "request.page_not_found")
    user_id = require_user(request)[0]
    fields = await read_json(request)
    try:
        values = quotation_manager.validate_fields(fields)
    except (ValueError, OverflowError):
        _error(request, 400, "invalid_quotation", "quotation.invalid")
    try:
        updated = db_manager.update_cotton_quotation(int(row_number), user_id, values)
    except db_manager.DatabaseError:
        logging.exception("Could not update cotton quotation")
        _error(request, 500, "database_error", "request.database_read_error")
    if not updated:
        _error(request, 404, "quotation_not_found", "quotation.not_editable")
    return json_response({"ok": True})
