"""Recoverable email attachment analysis and transactional imports."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import threading

import db_manager
from docs_analysis import excel_analysis, image_analysis, pdf_analysis
from business_managers import quotation_manager
from docs_analysis.document_ai import FIELD_PATTERNS


DOCUMENT_CATEGORIES = {
    "bill_of_lading", "phytosanitary_certificate", "certificate_of_origin",
    "fumigation_certificate", "warehouse_manifest", "warehouse_warrant",
    "warehouse_receipt", "commercial_invoice", "packing_list",
    "bank_payment", "payment_receipt",
}
PROCESSING_LOCK = threading.Lock()
LOGGER = logging.getLogger(__name__)

EDITABLE_FIELDS = tuple(
    field for field in db_manager.WAYBILL_FIELDS
    if field not in {"COO_NUMBER", "PHYTOSANITARY_NUMBER"}
) + (
    "certificate_number", "document_number",
    *(field for field in FIELD_PATTERNS if field != "BL_NUMBER"),
)
CONTAINER_FIELDS = (
    "container_number", "gross_weight", "tare_weight", "net_weight",
    "package_count", "package_variance", "net_weight_variance",
)
RECEIPT_TOTALS = {
    "gross_weight": "total_gross_weight", "tare_weight": "total_tare_weight",
    "net_weight": "total_net_weight", "package_count": "total_package_count",
    "package_variance": "package_variance", "net_weight_variance": "net_weight_variance",
}


class AttachmentError(ValueError):
    pass


def require_attachment(connection, user_id, attachment_id):
    row = connection.execute(
        """SELECT e.attachment_key_verified, e.attachment_key_fingerprint, u.mail_read_key
           FROM received_email_attachments a
           JOIN received_emails e ON e.id = a.email_id
           JOIN users u ON u.id = a.owner_user_id
           WHERE a.id = ? AND u.id = ? AND u.mail_address_verified = 1
             AND u.mail_address = e.sender_address COLLATE BINARY""",
        (attachment_id, user_id),
    ).fetchone()
    if row is None:
        raise AttachmentError("not_found")
    if not row[0] or not row[2] or row[1] != db_manager.mail_key_fingerprint(row[2]):
        raise AttachmentError("mail_key_required")
    cursor = connection.execute(
        "SELECT * FROM received_email_attachments WHERE id = ? AND owner_user_id = ?",
        (attachment_id, user_id),
    )
    attachment = cursor.fetchone()
    if attachment is None:
        raise AttachmentError("not_found")
    return dict(zip((item[0] for item in cursor.description), attachment))


def linked_order(connection, attachment, user_id):
    if attachment["related_document_id"] is None:
        return None
    row = connection.execute(
        """SELECT d.order_id FROM order_related_documents d JOIN orders o ON o.id = d.order_id
           WHERE d.id = ? AND d.user_id = ? AND o.user_id = ?""",
        (attachment["related_document_id"], user_id, user_id),
    ).fetchone()
    return row[0] if row else None


def _editable_analysis(connection, user_id, email_id, attachment_id):
    attachment = require_attachment(connection, user_id, attachment_id)
    if attachment["email_id"] != email_id:
        raise AttachmentError("not_found")
    if attachment["related_document_id"] is not None or attachment["processing_status"] not in {"unlinked", "failed"}:
        raise AttachmentError("analysis_unavailable")
    analysis = json.loads(attachment["analysis_json"] or "{}")
    if analysis.get("category") not in DOCUMENT_CATEGORIES:
        raise AttachmentError("analysis_unavailable")
    return attachment, analysis


def _revision(raw):
    return hashlib.sha256((raw or "{}").encode("utf-8")).hexdigest()


def get_analysis(user_id, email_id, attachment_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        attachment, analysis = _editable_analysis(connection, user_id, email_id, attachment_id)
        fields = analysis.get("fields") or {}
        waybill = analysis.get("waybill") or {}
        values = {
            field: str(waybill.get(field) or fields.get(field) or fields.get(field.lower()) or
                       (analysis.get("document_ai", {}).get("semantic", {}).get("fields", {}).get(field, "")))
            for field in EDITABLE_FIELDS
        }
        receipt = analysis.get("warehouse_receipt")
        suggested = analysis.get("suggested_fields") or {}
        return {
            "revision": _revision(attachment["analysis_json"]),
            "category": analysis["category"], "fields": values,
            "warehouse_receipt": receipt, "text": analysis.get("text") or "",
            "suggested_fields": {
                field: value
                for field in EDITABLE_FIELDS
                if not values.get(field) and isinstance(value := suggested.get(field), str)
            },
            "vision_review": analysis.get("vision_review"),
        }


def save_analysis(user_id, email_id, attachment_id, revision, fields, receipt):
    if (not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision)
            or not isinstance(fields, dict) or set(fields) != set(EDITABLE_FIELDS)
            or any(not isinstance(value, str) or len(value) > 500 for value in fields.values())):
        raise ValueError("Invalid recognized fields")
    fields = {key: value.strip() for key, value in fields.items()}
    if len(fields["BL_NUMBER"]) > 200:
        raise ValueError("Invalid waybill number")
    with PROCESSING_LOCK, closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        attachment, analysis = _editable_analysis(connection, user_id, email_id, attachment_id)
        if revision != _revision(attachment["analysis_json"]):
            raise AttachmentError("analysis_changed")
        if analysis["category"] == "warehouse_manifest":
            if (not isinstance(receipt, dict) or set(receipt) != {"weight_unit", "weighing_place", "containers"}
                    or not isinstance(receipt["weight_unit"], str)
                    or receipt["weight_unit"] not in {"KG", "KGS", "MT", "TON", "TONS"}
                    or not isinstance(receipt["weighing_place"], str) or len(receipt["weighing_place"]) > 500
                    or not isinstance(receipt["containers"], list)
                    or not 1 <= len(receipt["containers"]) <= 1000):
                raise ValueError("Invalid warehouse receipt")
            containers = []
            seen = set()
            for row in receipt["containers"]:
                if (not isinstance(row, dict) or set(row) != set(CONTAINER_FIELDS)
                        or any(not isinstance(value, str) or len(value) > 200 for value in row.values())):
                    raise ValueError("Invalid container")
                number = row["container_number"].strip()
                if not number or number.casefold() in seen:
                    raise ValueError("Invalid container number")
                seen.add(number.casefold())
                item = {"container_number": number}
                for field in CONTAINER_FIELDS[1:]:
                    value = row[field].strip()
                    if value and (not re.fullmatch(r"[-+]?\d{1,15}(?:\.\d{1,6})?", value)
                                  or (field not in {"package_variance", "net_weight_variance"} and Decimal(value) < 0)):
                        raise ValueError("Invalid container quantity")
                    item[field] = value or None
                if item["net_weight"] is None:
                    raise ValueError("Container net weight is required")
                containers.append(item)
            stored_receipt = deepcopy(analysis.get("warehouse_receipt") or {})
            stored_receipt.update({
                "bl_number": fields["BL_NUMBER"], "weight_unit": receipt["weight_unit"],
                "weighing_place": receipt["weighing_place"].strip(), "containers": containers,
            })
            for field, total in RECEIPT_TOTALS.items():
                values = [Decimal(row[field]) for row in containers if row[field] is not None]
                stored_receipt[total] = format(sum(values, Decimal(0)), "f") if len(values) == len(containers) else None
            analysis["warehouse_receipt"] = stored_receipt
        elif receipt is not None:
            raise ValueError("Unexpected warehouse receipt")
        stored_fields = analysis.setdefault("fields", {})
        document_semantic = analysis.setdefault("document_ai", {}).setdefault("semantic", {}).setdefault("fields", {})
        waybill = analysis.get("waybill")
        for field, value in fields.items():
            stored_fields[field] = value
            if field.lower() in stored_fields and field.lower() != field:
                stored_fields[field.lower()] = value
            if isinstance(waybill, dict) and field in db_manager.WAYBILL_FIELDS:
                waybill[field] = value
            if field in FIELD_PATTERNS:
                document_semantic[field] = value
        analysis["_manual_reviewed"] = True
        connection.execute(
            """UPDATE received_email_attachments SET analysis_json = ?, processing_status = 'unlinked',
               processing_error = NULL WHERE id = ?""",
            (json.dumps(analysis, ensure_ascii=False, allow_nan=False), attachment_id),
        )


def link_in_transaction(connection, user_id, attachment_id, order_id, number=None, new_order=False):
    attachment = require_attachment(connection, user_id, attachment_id)
    analysis = json.loads(attachment["analysis_json"] or "{}")
    if analysis.get("category") not in DOCUMENT_CATEGORIES:
        raise AttachmentError("not_recognized")
    recognized_number = str(
        (analysis.get("waybill") or {}).get("BL_NUMBER")
        or (analysis.get("fields") or {}).get("BL_NUMBER") or ""
    ).strip()
    if analysis["category"] == "bill_of_lading":
        if number is not None and number != recognized_number:
            raise AttachmentError("bl_number_mismatch")
        number = recognized_number
    existing = linked_order(connection, attachment, user_id)
    if existing is not None:
        if existing != order_id:
            raise AttachmentError("already_linked")
        if number is not None and not connection.execute(
            "SELECT 1 FROM waybill_documents WHERE related_document_id = ? AND BL_NUMBER = ?",
            (attachment["related_document_id"], number),
        ).fetchone():
            raise AttachmentError("already_linked")
        return existing
    if not connection.execute(
        "SELECT 1 FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
    ).fetchone():
        raise AttachmentError("not_found")
    analysis = deepcopy(analysis)
    number = number if number is not None else recognized_number
    if not number:
        raise AttachmentError("missing_bl_number")
    if not new_order and analysis["category"] != "bill_of_lading" and not connection.execute(
        "SELECT 1 FROM waybills WHERE BL_NUMBER = ? AND order_id = ?", (number, order_id)
    ).fetchone():
        raise AttachmentError("not_found")
    analysis.setdefault("fields", {})["BL_NUMBER"] = number
    analysis["waybill"] = {**(analysis.get("waybill") or {}), "BL_NUMBER": number}
    if analysis.get("warehouse_receipt"):
        analysis["warehouse_receipt"]["bl_number"] = number
    analysis.pop("waybill_error", None)
    cursor = connection.execute(
        """INSERT INTO order_related_documents
           (order_id, user_id, filename, content_type, size_bytes, content, analysis_status)
           VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
        (order_id, user_id, attachment["filename"] or "attachment",
         attachment["content_type"], len(attachment["content"]), attachment["content"]),
    )
    document_id = cursor.lastrowid
    db_manager._merge_recognized_waybill(
        connection, user_id, order_id, document_id, analysis, allow_create=new_order
    )
    if analysis.get("waybill_error"):
        raise AttachmentError(analysis["waybill_error"])
    connection.execute(
        """UPDATE order_related_documents SET category = ?, analysis_json = ?,
           recognized_text = ?, analysis_status = 'complete' WHERE id = ?""",
        (analysis["category"], json.dumps(analysis, ensure_ascii=False, allow_nan=False),
         analysis.get("text"), document_id),
    )
    connection.execute(
        """UPDATE received_email_attachments SET related_document_id = ?,
           processing_status = 'linked', processing_error = NULL WHERE id = ?""",
        (document_id, attachment_id),
    )
    return order_id


def associate(user_id, email_id, attachment_id, order_id, number=None):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        attachment = require_attachment(connection, user_id, attachment_id)
        if attachment["email_id"] != email_id:
            raise AttachmentError("not_found")
        if number is None and json.loads(attachment["analysis_json"] or "{}").get("category") != "bill_of_lading":
            raise AttachmentError("missing_bl_number")
        return link_in_transaction(connection, user_id, attachment_id, order_id, number)


def analyze(filename, content, content_type=""):
    extension = Path(filename or "").suffix.lower()
    if extension not in excel_analysis.EXCEL_EXTENSIONS | image_analysis.IMAGE_EXTENSIONS | {".pdf"}:
        extension = {
            "application/pdf": ".pdf",
            "application/vnd.ms-excel": ".xls",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            **{mime: suffix for suffix, mime in image_analysis.IMAGE_MIME_TYPES.items()},
        }.get(content_type, extension)
    if extension in excel_analysis.EXCEL_EXTENSIONS:
        manifest = excel_analysis.analyze_warehouse_manifest(content)
        if manifest is not None:
            text = excel_analysis.extract_excel_text(content)
            from docs_analysis.document_ai import analyze_document
            from docs_analysis.llm.ollama_client import analyze_document_with_qwen
            tables = [{"rows": [
                {"text": str(container), "cells": [
                    {"text": str(value), "bbox": None, "confidence": 1.0}
                    for value in container.values()
                ], "bbox": None}
                for container in manifest.get("containers") or []
            ], "bbox": None}]
            document_ai = analyze_document(
                text, tables=tables, category="warehouse_manifest",
            )
            return {
                "category": "warehouse_manifest", "matched": True,
                "fields": {"BL_NUMBER": manifest["bl_number"]},
                "warehouse_receipt": manifest,
                "text": text,
                "document_ai": document_ai,
                "qwen": analyze_document_with_qwen(text, tables=tables),
            }, []
        quotations = excel_analysis.extract_template_quotation_rows(content)
        if quotations:
            return {"category": "quotation"}, quotations
        excel_result = excel_analysis.build_excel_analysis(content)
        return {
            "category": excel_result["category"],
            "matched": excel_result["matched"],
            "fields": excel_result["fields"],
            "text": excel_result["text"],
            "document_ai": excel_result["document_ai"],
            "qwen": excel_result["qwen"],
        }, []
    if extension == ".pdf":
        return pdf_analysis.analyze_pdf_shipping_document(content), []
    if extension in image_analysis.IMAGE_MIME_TYPES:
        return image_analysis.analyze_image_shipping_document(f"attachment{extension}", content, "zh-CN"), []
    return {"category": None}, []


def import_quotations(connection, attachment, matches):
    validated = []
    for config, sheet, records in matches:
        product = next(key for key, value in quotation_manager.PRODUCT_QUOTATION_KEYS.items()
                       if value == config["key"])
        for source_row, values in records:
            fields = {}
            for column, value in values.items():
                fields[column] = "" if value is None else str(value)
            values = quotation_manager.validate_fields(fields, product=product)
            if not values.get("batch_number"):
                raise AttachmentError("invalid_quotation")
            validated.append((config, sheet, source_row, values))
    cursor = connection.execute(
        """INSERT INTO uploads (user_id, filename, content_type, size_bytes, content)
           VALUES (?, ?, ?, ?, ?)""",
        (attachment["owner_user_id"], attachment["filename"] or "attachment",
         attachment["content_type"], len(attachment["content"]), attachment["content"]),
    )
    upload_id = cursor.lastrowid
    for config, sheet, source_row, values in validated:
        columns = tuple(values)
        connection.execute(
            f"""INSERT INTO {config['table']}
                ({', '.join(columns)}, quotation_date, source_upload_id,
                 source_sheet_name, source_row_number, source_filename, owner_user_id)
                VALUES ({', '.join('?' for _ in columns)}, date('now'), ?, ?, ?, ?, ?)""",
            (*values.values(), upload_id, sheet, source_row, attachment["filename"],
             attachment["owner_user_id"]),
        )
    connection.execute(
        """UPDATE received_email_attachments SET source_upload_id = ?,
           processing_status = 'imported', processing_error = NULL WHERE id = ?""",
        (upload_id, attachment["id"]),
    )


def process_one(database_path, attachment_id):
    with PROCESSING_LOCK:
        with closing(sqlite3.connect(database_path)) as connection:
            row = connection.execute(
                "SELECT owner_user_id FROM received_email_attachments WHERE id = ?", (attachment_id,)
            ).fetchone()
            if row is None or row[0] is None:
                return
            user_id = row[0]
            raw_analysis = None
            try:
                attachment = require_attachment(connection, user_id, attachment_id)
            except AttachmentError:
                return
        if attachment["processing_status"] not in {"pending", "unlinked"}:
            return
        try:
            if attachment["processing_status"] == "unlinked":
                analysis, quotations = json.loads(attachment["analysis_json"]), []
                if analysis.get("_manual_reviewed"):
                    return
            else:
                analysis, quotations = analyze(
                    attachment["filename"], attachment["content"], attachment["content_type"]
                )
            raw_analysis = json.dumps(analysis, ensure_ascii=False, allow_nan=False)
            with closing(sqlite3.connect(database_path)) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                current = require_attachment(connection, user_id, attachment_id)
                if current["processing_status"] not in {"pending", "unlinked"}:
                    return
                status = "unlinked" if analysis.get("category") in DOCUMENT_CATEGORIES else "unrecognized"
                connection.execute(
                    """UPDATE received_email_attachments SET analysis_json = ?,
                       processing_status = ?, processing_error = NULL WHERE id = ?""",
                    (raw_analysis, status, attachment_id),
                )
                if quotations:
                    import_quotations(connection, current, quotations)
                elif status == "unlinked":
                    number = str((analysis.get("waybill") or {}).get("BL_NUMBER")
                                 or (analysis.get("fields") or {}).get("BL_NUMBER") or "").strip()
                    match = connection.execute(
                        """SELECT w.order_id FROM waybills w JOIN orders o ON o.id = w.order_id
                           WHERE w.BL_NUMBER = ? AND o.user_id = ?""", (number, user_id),
                    ).fetchone()
                    if match:
                        link_in_transaction(connection, user_id, attachment_id, match[0], number)
        except (ValueError, TypeError, OSError, sqlite3.Error, RuntimeError,
                ImportError, subprocess.SubprocessError, excel_analysis.ExcelAnalysisError,
                pdf_analysis.PdfAnalysisError) as error:
            # Isolate a bad attachment; keep the original file and a visible retryable failure.
            LOGGER.exception("Could not process email attachment %s", attachment_id)
            with closing(sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    """UPDATE received_email_attachments SET processing_status = 'failed',
                       processing_error = ?, analysis_json = COALESCE(?, analysis_json)
                       WHERE id = ? AND processing_status IN ('pending', 'unlinked')""",
                    (str(error) if isinstance(error, AttachmentError) else "analysis_failed",
                     raw_analysis, attachment_id),
                )


def process_pending(database_path, stop_event=None):
    with closing(sqlite3.connect(database_path)) as connection:
        ids = connection.execute(
            """SELECT a.id FROM received_email_attachments a
               JOIN received_emails e ON e.id = a.email_id
               WHERE a.owner_user_id IS NOT NULL AND e.attachment_key_verified = 1
                 AND a.processing_status IN ('pending', 'unlinked')
               ORDER BY a.id"""
        ).fetchall()
    for (attachment_id,) in ids:
        if stop_event is not None and stop_event.is_set():
            return
        process_one(database_path, attachment_id)


def retry(user_id, email_id, attachment_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        attachment = require_attachment(connection, user_id, attachment_id)
        if attachment["email_id"] != email_id:
            raise AttachmentError("not_found")
        stale_link = (attachment["processing_status"] == "linked"
                      and linked_order(connection, attachment, user_id) is None)
        if attachment["processing_status"] not in {"failed", "unrecognized", "unlinked", "pending"} and not stale_link:
            raise AttachmentError("already_processed")
        connection.execute(
            """UPDATE received_email_attachments SET processing_status = 'pending',
               processing_error = NULL WHERE id = ?""", (attachment_id,),
        )


def metadata(connection, user_id, email_id=None):
    rows = connection.execute(
        """SELECT a.id, a.email_id, a.filename, a.content_type, a.processing_status,
                  a.analysis_json, a.processing_error, d.order_id, a.source_upload_id,
                  e.attachment_key_verified, e.attachment_key_fingerprint, u.mail_read_key
           FROM received_email_attachments a
           JOIN received_emails e ON e.id = a.email_id
           JOIN users u ON u.id = a.owner_user_id
           LEFT JOIN order_related_documents d ON d.id = a.related_document_id AND d.user_id = u.id
           WHERE u.id = ? AND u.mail_address_verified = 1
             AND u.mail_address = e.sender_address COLLATE BINARY
             AND (? IS NULL OR e.id = ?) ORDER BY a.id""",
        (user_id, email_id, email_id),
    ).fetchall()
    result = {}
    for row in rows:
        analysis = json.loads(row[5] or "{}")
        status = row[4]
        if status == "linked" and row[7] is None:
            status = "unlinked"
        authorized = bool(row[9] and row[11] and row[10] == db_manager.mail_key_fingerprint(row[11]))
        if not authorized and status not in {"linked", "imported"}:
            status = "blocked"
        result.setdefault(row[1], []).append({
            "id": row[0], "filename": row[2], "content_type": row[3],
            "status": status, "category": analysis.get("category")
            if analysis.get("category") in DOCUMENT_CATEGORIES | {"quotation"} else None,
            "bl_number": (analysis.get("waybill") or {}).get("BL_NUMBER")
            or (analysis.get("fields") or {}).get("BL_NUMBER"),
            "error": row[6], "order_id": row[7], "upload_id": row[8],
            "processing_allowed": authorized,
            "manually_reviewed": bool(analysis.get("_manual_reviewed")),
        })
    return result
