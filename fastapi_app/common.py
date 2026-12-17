"""Shared request and response helpers for the FastAPI endpoints."""

import json
import logging
import mimetypes
from email import policy
from email.parser import BytesParser
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, Response

import auth_manager
import db_manager
from i18n import get_locale, translate

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def locale(request: Request) -> str:
    cookies = SimpleCookie()
    try:
        cookies.load(request.headers.get("cookie", ""))
    except CookieError:
        language_cookie = None
    else:
        language_cookie = cookies.get("language")
    preferred = request.query_params.get("locale") or (
        language_cookie.value if language_cookie else None
    )
    return get_locale(request.headers.get("accept-language", ""), preferred)


def message(request: Request, key: str, **values) -> str:
    return translate(locale(request), key, **values)


def json_response(data, status_code: int = 200, cookie: str | None = None) -> JSONResponse:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if cookie is not None:
        headers["Set-Cookie"] = cookie
    return JSONResponse(data, status_code=status_code, headers=headers,
                        media_type="application/json; charset=utf-8")


def file_response(content: bytes, content_type: str, filename: str) -> Response:
    return Response(
        content,
        media_type=content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def require_user(request: Request):
    try:
        user = auth_manager.get_current_user(request.headers.get("cookie", ""))
    except db_manager.DatabaseError as error:
        logging.exception("Could not read the current session")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    if user is None:
        raise ApiError(401, "unauthorized", message(request, "auth.login_required"))
    return user


async def read_json(request: Request, array_fields=(), object_fields=(), max_bytes=MAX_JSON_BYTES):
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError as error:
        raise ApiError(400, "invalid_length", message(request, "request.invalid_length")) from error
    if length <= 0 or length > max_bytes:
        raise ApiError(400, "invalid_size", message(request, "request.invalid_form_size"))
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        raise ApiError(400, "invalid_content_type", message(request, "request.invalid_form_type"))
    try:
        fields = json.loads((await request.body()).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ApiError(400, "invalid_json", message(request, "request.invalid_form_content")) from error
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
        raise ApiError(400, "invalid_fields", message(request, "request.invalid_form_content"))
    return fields


async def read_uploads(request: Request):
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError as error:
        raise ApiError(400, "invalid_length", message(request, "request.invalid_length")) from error
    if length <= 0:
        raise ApiError(400, "missing_file", message(request, "upload.select_file"))
    if length > MAX_UPLOAD_BYTES:
        raise ApiError(413, "file_too_large", message(request, "upload.too_large"))
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ApiError(400, "invalid_content_type", message(request, "upload.invalid_type"))
    body = await request.body()
    if len(body) != length:
        raise ApiError(400, "incomplete_upload", message(request, "upload.incomplete"))
    parsed = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    )
    parts = [
        part for part in parsed.iter_parts()
        if part.get_content_disposition() == "form-data"
        and part.get_param("name", header="content-disposition") == "file"
        and part.get_filename()
    ]
    if not parts:
        raise ApiError(400, "missing_file", message(request, "upload.select_file"))
    return [
        (Path(part.get_filename()).name,
         mimetypes.guess_type(part.get_filename())[0] or "application/octet-stream",
         part.get_payload(decode=True) or b"")
        for part in parts
    ]
