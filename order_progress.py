from decimal import Decimal, InvalidOperation, localcontext
import json
import re

import db_manager
import docs_analysis.pdf_analysis as pdf_analysis
import sale_manager


DOCUMENT_TYPES = {"bill_of_lading", "certificate_of_origin", "phytosanitary_certificate"}
WEIGHT_UNITS = {
    "MT": "MT", "MTS": "MT", "TON": "MT", "TONS": "MT",
    "KG": "KG", "KGS": "KG", "KILO": "KG", "KILOS": "KG",
    "LB": "LB", "LBS": "LB",
}


def _weight_kg(value, unit):
    raw = str(value if value is not None else "").strip()
    normalized_unit = WEIGHT_UNITS.get(str(unit or "").strip().upper())
    if not normalized_unit or len(raw) > 64 or not re.fullmatch(
        r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", raw
    ):
        return None
    weight = Decimal(raw.replace(",", ""))
    return weight * sale_manager.WEIGHT_IN_KG[normalized_unit]


def get_order_progress(user_id, order_id):
    data = db_manager.order_progress_data(user_id, order_id)
    if data is None:
        return None
    quantity, waybills, documents, sales = data
    with localcontext() as context:
        context.prec = 100
        try:
            order_quantity = Decimal(str(quantity))
        except InvalidOperation:
            order_quantity = Decimal(0)
        if not order_quantity.is_finite() or order_quantity <= 0:
            order_quantity = None

        missing_weights = 0
        shipped = Decimal(0)
        categories = {number: set() for number, _, _ in waybills}
        for _, weight, unit in waybills:
            amount = _weight_kg(weight, unit)
            if amount is None:
                missing_weights += 1
            else:
                shipped += amount

        uncounted_documents = 0
        invalid_warehouse_weights = 0
        warehouse = Decimal(0)
        for category, analysis_status, text, number, analysis_json in documents:
            if category == "warehouse_manifest":
                analysis = json.loads(analysis_json) if analysis_json else {}
                receipt = analysis.get("warehouse_receipt") or {}
                amount = _weight_kg(
                    receipt.get("total_net_weight"), receipt.get("weight_unit")
                ) if analysis_status == "complete" else None
                if amount is None:
                    invalid_warehouse_weights += 1
                else:
                    warehouse += amount
            if analysis_status != "complete":
                uncounted_documents += 1
                continue
            if category is None and text:
                analysis = pdf_analysis.analyze_shipping_document_text(text)
                if analysis["category"] in DOCUMENT_TYPES | {"fumigation_certificate"}:
                    category = analysis["category"]
                    number = analysis["fields"].get("BL_NUMBER")
            if category in DOCUMENT_TYPES:
                if number in categories:
                    categories[number].add(category)
                else:
                    uncounted_documents += 1
            elif category is None:
                uncounted_documents += 1

        sold = Decimal(0)
        invalid_sales = 0
        for weight, unit in sales:
            amount = _weight_kg(weight, unit)
            if amount is None:
                invalid_sales += 1
            else:
                sold += amount
        order_kg = order_quantity * Decimal(1000) if order_quantity is not None else None
        return {
            "shipment_percent": float(shipped / order_kg * 100) if order_kg else None,
            "warehouse_percent": float(warehouse / order_kg * 100) if order_kg else None,
            "sales_percent": float(sold / order_kg * 100) if order_kg else None,
            "documents_percent": (
                sum(len(items) for items in categories.values()) * 100 / (len(DOCUMENT_TYPES) * len(categories))
                if categories else 0
            ),
            "missing_waybill_weights": missing_weights,
            "invalid_warehouse_weights": invalid_warehouse_weights,
            "uncounted_documents": uncounted_documents,
            "invalid_sales": invalid_sales,
        }
