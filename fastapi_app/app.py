"""Native FastAPI application and server lifecycle."""

from contextlib import asynccontextmanager
import logging
import os
import threading
from urllib.error import URLError

from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.exceptions import HTTPException

import api_server
import auth_manager
from business_managers import outcall_api, products_pricing
import db_manager
from i18n import get_locale, get_messages
from mail_server import mail_server

from fastapi_app.common import ApiError, json_response, locale, message, read_json


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_manager.initialize_database()
    db_manager.purge_abandoned_financial_uploads()
    pending = db_manager.prepare_origin_certificate_reanalysis()
    if pending:
        threading.Thread(
            target=api_server.resume_pending_document_analysis,
            args=(pending, get_locale(os.environ.get("LANG", ""))),
            daemon=True,
        ).start()
    address = os.environ.get("MAIL_ADDRESS", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    stop = None
    worker = None
    if address and password:
        stop = threading.Event()
        worker = threading.Thread(
            target=mail_server.run_polling,
            args=(address, password, db_manager.DATABASE_PATH, stop),
            name="mail-poller",
            daemon=True,
        )
        worker.start()
    else:
        logging.warning("Mail polling disabled: MAIL_ADDRESS and MAIL_PASSWORD must be configured")
    try:
        yield
    finally:
        if stop is not None and worker is not None:
            stop.set()
            worker.join(timeout=1)
            if worker.is_alive():
                logging.warning("Mail polling is still finishing during API shutdown")


app = FastAPI(lifespan=lifespan, redirect_slashes=False)


@app.middleware("http")
async def cors_and_options(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method == "OPTIONS":
        if origin and origin not in api_server.CORS_ORIGINS:
            return json_response(
                {"error": {"code": "origin_not_allowed", "message": "This origin is not allowed."}},
                403,
            )
        response = Response(status_code=204, headers={
            "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "600",
            "Content-Length": "0",
        })
    else:
        response = await call_next(request)
    if origin in api_server.CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, error: ApiError):
    return json_response(
        {"error": {"code": error.code, "message": error.message}}, error.status
    )


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, error: HTTPException):
    if error.status_code in (404, 405):
        return json_response({"error": {
            "code": "not_found",
            "message": message(request, "request.page_not_found"),
        }}, 404)
    return json_response({"error": {"code": "http_error", "message": str(error.detail)}}, error.status_code)


@app.get("/api/health")
def health():
    return json_response({"status": "ok"})


@app.get("/api/translations")
def translations(request: Request):
    selected = get_locale(request.headers.get("accept-language", ""), request.query_params.get("locale", ""))
    return json_response({"locale": selected, "messages": get_messages(selected)})


@app.get("/api/session")
def session(request: Request):
    try:
        user = auth_manager.get_current_user(request.headers.get("cookie", ""))
    except db_manager.DatabaseError as error:
        logging.exception("Could not read the current session")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    return json_response({
        "authenticated": user is not None,
        "user": {"id": user[0], "username": user[1]} if user is not None else None,
        "locale": locale(request),
    })


@app.post("/api/auth")
async def authenticate(request: Request):
    fields = await read_json(request)
    try:
        body, status, cookie = auth_manager.authenticate(fields)
    except auth_manager.AuthError as error:
        raise ApiError(error.status, error.code, message(request, error.message_key)) from error
    except db_manager.DatabaseError as error:
        logging.exception("Authentication database operation failed")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    return json_response(body, status, cookie)


@app.post("/api/logout")
def logout(request: Request):
    try:
        cookie = auth_manager.logout(request.headers.get("cookie", ""))
    except db_manager.DatabaseError as error:
        logging.exception("Could not delete the session")
        raise ApiError(500, "database_error", message(request, "request.database_read_error")) from error
    return json_response({"ok": True}, cookie=cookie)


@app.get("/api/market-prices")
def market_prices(request: Request):
    try:
        return json_response(outcall_api.get_market_prices())
    except outcall_api.MarketDataUnavailable as error:
        raise ApiError(502, "market_data_unavailable", message(request, "market.unavailable")) from error


@app.get("/api/usd-cny-rate")
def usd_cny_rate(request: Request):
    try:
        return json_response({"usd_cny": outcall_api.get_usd_cny_rate()})
    except (URLError, TimeoutError, OSError, ValueError, TypeError) as error:
        logging.warning("Could not retrieve USD/CNY rate: %s", type(error).__name__)
        raise ApiError(502, "exchange_rate_unavailable", message(request, "market.fx_unavailable")) from error


@app.get("/api/market-history")
def market_history(request: Request):
    try:
        return json_response(outcall_api.get_market_history(request.query_params.get("asset", "")))
    except outcall_api.InvalidMarketAsset as error:
        raise ApiError(400, "invalid_market_asset", message(request, "market.invalid_asset")) from error
    except outcall_api.MarketDataUnavailable as error:
        raise ApiError(502, "market_history_unavailable", message(request, "market.history_unavailable")) from error


@app.post("/api/sudan-cotton-pricing")
async def sudan_pricing(request: Request):
    fields = await read_json(request)
    try:
        return json_response(products_pricing.calculate_sudan_cotton_pricing(fields))
    except products_pricing.PricingInputError as error:
        raise ApiError(400, "invalid_pricing_input", message(request, "market.sudan_pricing_invalid_input")) from error


@app.post("/api/product-pricing")
async def product_pricing(request: Request):
    fields = await read_json(request)
    try:
        return json_response(products_pricing.calculate_product_purchase_pricing(fields))
    except products_pricing.PricingInputError as error:
        raise ApiError(400, "invalid_product_pricing_input", message(request, "market.product_pricing_invalid_input")) from error


from fastapi_app.core_routes import router as core_router
from fastapi_app.mail_routes import router as mail_router
from fastapi_app.order_routes import router as order_router

app.include_router(core_router)
app.include_router(mail_router)
app.include_router(order_router)
