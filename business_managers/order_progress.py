from decimal import Decimal, InvalidOperation, localcontext
import json

import db_manager
import docs_analysis.pdf_analysis as pdf_analysis
from business_managers import sale_manager


DOCUMENT_TYPES = {"bill_of_lading", "certificate_of_origin", "phytosanitary_certificate"}


def get_order_progress(user_id, order_id):
    data = db_manager.order_progress_data(user_id, order_id)
    if data is None:
        return None
    quantity, waybills, documents, sales, transfers = data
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
        categories = {number: set() for number, _, _, _ in waybills}
        receipt_weight = Decimal(0)
        invalid_outbound_receipts = 0
        for _, weight, unit, receipt_json in waybills:
            amount = sale_manager._weight_kg(weight, unit, sale_manager.PROGRESS_WEIGHT_UNITS)
            if amount is None:
                missing_weights += 1
            else:
                shipped += amount
            if receipt_json:
                try:
                    receipt = json.loads(receipt_json)
                    amount = sale_manager._weight_kg(
                        receipt["total_net_weight"], receipt["weight_unit"],
                    )
                except (ValueError, KeyError, TypeError):
                    amount = None
                if amount is None or amount <= 0:
                    invalid_outbound_receipts += 1
                else:
                    receipt_weight += amount

        uncounted_documents = 0
        invalid_warehouse_weights = 0
        warehouse = Decimal(0)
        for category, analysis_status, text, number, analysis_json in documents:
            if category == "warehouse_manifest":
                analysis = json.loads(analysis_json) if analysis_json else {}
                receipt = analysis.get("warehouse_receipt") or {}
                amount = sale_manager._weight_kg(
                    receipt.get("total_net_weight"), receipt.get("weight_unit"),
                    sale_manager.PROGRESS_WEIGHT_UNITS,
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
            amount = sale_manager._weight_kg(weight, unit, sale_manager.PROGRESS_WEIGHT_UNITS)
            if amount is None:
                invalid_sales += 1
            else:
                sold += amount
        transferred = Decimal(0)
        invalid_outbound_transfers = 0
        for (weight,) in transfers:
            amount = sale_manager._weight_kg(weight, "KG", sale_manager.PROGRESS_WEIGHT_UNITS)
            if amount is None or amount <= 0:
                invalid_outbound_transfers += 1
            else:
                transferred += amount
        order_kg = order_quantity * Decimal(1000) if order_quantity is not None else None
        return {
            "shipment_percent": float(shipped / order_kg * 100) if order_kg else None,
            "warehouse_percent": float(warehouse / order_kg * 100) if order_kg else None,
            "sales_percent": float(sold / order_kg * 100) if order_kg else None,
            "outbound_percent": float(transferred / receipt_weight * 100) if receipt_weight else 0,
            "documents_percent": (
                sum(len(items) for items in categories.values()) * 100 / (len(DOCUMENT_TYPES) * len(categories))
                if categories else 0
            ),
            "missing_waybill_weights": missing_weights,
            "invalid_warehouse_weights": invalid_warehouse_weights,
            "uncounted_documents": uncounted_documents,
            "invalid_sales": invalid_sales,
            "invalid_outbound_receipts": invalid_outbound_receipts,
            "invalid_outbound_transfers": invalid_outbound_transfers,
        }
