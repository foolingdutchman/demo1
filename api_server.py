import logging
import os
from pathlib import Path
import threading

import docs_analysis.ai_analysis as ai_analysis
import db_manager
import docs_analysis.image_analysis as image_analysis
import local_environment
import docs_analysis.pdf_analysis as pdf_analysis
from business_managers import receipt_manager
from docs_analysis.ai_analysis import TEXT_EXTENSIONS, decode_text_file
from docs_analysis.excel_analysis import EXCEL_EXTENSIONS, ExcelAnalysisError, build_excel_analysis
from i18n import translate
from docs_analysis.image_analysis import is_image_file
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


def main():
    import uvicorn
    from fastapi_app.app import app

    uvicorn.run(app, host=SERVER_HOST, port=SERVER_PORT)


if __name__ == "__main__":
    main()
