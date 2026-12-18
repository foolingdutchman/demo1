import unittest
from io import BytesIO
from unittest.mock import patch
from openpyxl import Workbook

from docs_analysis.excel_analysis import build_excel_analysis
from docs_analysis.document_ai import analyze_document, analyze_layout, classify_document


class DocumentAiTests(unittest.TestCase):
    def test_classifies_supported_business_document_types(self):
        samples = {
            "certificate_of_origin": "CERTIFICATE OF ORIGIN\nCertificate No: COO-1",
            "phytosanitary_certificate": "PHYTOSANITARY CERTIFICATE\nNo: PHY-1",
            "commercial_invoice": "COMMERCIAL INVOICE\nInvoice No: INV-1",
            "packing_list": "PACKING LIST\nPacking List No: PL-1",
            "bill_of_lading": "BILL OF LADING\nB/L No: BL-1",
            "warehouse_manifest": "WAREHOUSE MANIFEST\n码单",
            "warehouse_warrant": "WAREHOUSE WARRANT\nNumber: W-1",
            "warehouse_receipt": "WAREHOUSE RECEIPT\nReceipt No: R-1",
            "bank_payment": "BANK PAYMENT ADVICE\nReference: PAY-1",
            "payment_receipt": "PAYMENT RECEIPT\nReceipt No: PR-1",
        }
        for category, text in samples.items():
            with self.subTest(category=category):
                result = classify_document(text)
                self.assertEqual(result["category"], category)
                self.assertGreater(result["confidence"], 0.6)

    def test_plant_quarantine_heading_beats_fumigation_body_reference(self):
        text = (
            "PLANT QUARANTINE FORM NO. 1\n"
            "MINISTRY OF AGRICULTURE\n"
            "PLANT QUARANTINE CERTIFICATE\n"
            "FUMIGATION CERTIFICATE\n"
            "Country of origin: Sudan\n"
        )
        result = classify_document(text)
        self.assertEqual(result["category"], "phytosanitary_certificate")
        self.assertIn("plant_health_combination", result["evidence"])

    def test_split_sudan_export_certificate_is_recognized_as_origin(self):
        text = (
            "ORIGINAL\nCERTIFICATE NO.: COO-1\nSUDAN\n"
            "1. TRANSPORT DETAILS\n4. COUNTRY OF ORIGIN\n"
            "INVOICE NUMBER\nEXPORTER\n"
            "EXPORT CONSIGNMENT DETAILS\nCERTIFICATE.\nSUDAN"
        )
        result = classify_document(text)
        self.assertEqual(result["category"], "certificate_of_origin")
        self.assertIn("sudan_export_form_combination", result["evidence"])

    def test_layout_uses_ocr_boxes_for_reading_order_and_table_cells(self):
        pages = [{
            "page": 1, "width": 1000, "height": 700,
            "items": [
                {"text": "Item", "bbox": [20, 120, 100, 145], "confidence": .98},
                {"text": "Qty", "bbox": [300, 120, 350, 145], "confidence": .95},
                {"text": "Cotton", "bbox": [20, 160, 100, 185], "confidence": .91},
                {"text": "10", "bbox": [300, 160, 340, 185], "confidence": .89},
                {"text": "COMMERCIAL INVOICE", "bbox": [20, 20, 300, 50], "confidence": .99},
            ],
        }]
        analysis = analyze_document(
            "COMMERCIAL INVOICE\nItem Qty\nCotton 10", pages
        )
        page = analysis["layout"]["pages"][0]
        self.assertEqual(page["blocks"][0]["role"], "title")
        self.assertEqual([item["text"] for item in page["items"]][0], "COMMERCIAL INVOICE")
        self.assertEqual(
            [item["reading_order"] for item in page["items"]],
            [0, 1, 2, 3, 4],
        )
        self.assertEqual(len(page["tables"]), 1)
        self.assertEqual(page["tables"][0]["rows"][1]["cells"][1]["text"], "10")
        self.assertGreater(analysis["ocr"]["average_confidence"], .9)

    def test_semantic_extraction_records_evidence_without_overwriting_conflicts(self):
        result = analyze_document(
            "COMMERCIAL INVOICE\nInvoice No: INV-123\nInvoice No: INV-456\n"
            "Invoice Date: 2026-12-01\nTotal Amount: 15,000 CNY"
        )
        semantic = result["semantic"]
        self.assertEqual(semantic["fields"]["invoice_date"], "2026-12-01")
        self.assertEqual(semantic["fields"]["amount"], "15,000")
        self.assertEqual(semantic["fields"]["currency"], "CNY")
        self.assertNotIn("invoice_number", semantic["fields"])
        self.assertEqual(
            semantic["field_evidence"]["invoice_number"]["candidates"],
            ["INV-123", "INV-456"],
        )

    def test_visual_regions_survive_layout_analysis(self):
        page = {"page": 1, "items": [], "visual_regions": [{
            "type": "red_mark", "bbox": [10, 20, 30, 40], "confidence": .8,
        }]}
        self.assertEqual(analyze_layout([page])[0]["visual_regions"], page["visual_regions"])

    def test_pp_structure_blocks_and_tables_replace_heuristics(self):
        table = {
            "rows": [{"text": "Cotton | 10", "cells": [
                {"text": "Cotton", "bbox": [10, 10, 100, 30], "confidence": .97},
                {"text": "10", "bbox": [100, 10, 150, 30], "confidence": .96},
            ], "bbox": [10, 10, 150, 30]}],
            "bbox": [10, 10, 150, 30], "confidence": .96,
            "html": "<table><tr><td>Cotton</td><td>10</td></tr></table>",
        }
        result = analyze_layout([{
            "page": 1,
            "items": [{"text": "COMMERCIAL INVOICE", "bbox": [10, 1, 150, 8], "confidence": .99}],
            "blocks": [
                {"role": "figure_title", "text": "COMMERCIAL INVOICE",
                 "bbox": [10, 1, 150, 8], "confidence": .95, "reading_order": 0},
                {"role": "table", "text": "<table>...</table>",
                 "bbox": [10, 10, 150, 30], "confidence": .96, "reading_order": 1},
            ],
            "tables": [table],
            "layout_provider": "PP-StructureV3",
        }])[0]
        self.assertEqual(result["layout_provider"], "PP-StructureV3")
        self.assertEqual(result["blocks"][0]["role"], "title")
        self.assertEqual(result["blocks"][1]["role"], "table")
        self.assertIs(result["tables"][0], table)

    def test_excel_invoice_uses_semantic_and_table_layers(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "COMMERCIAL INVOICE"
        sheet.append(["Item", "Quantity", "Unit Price"])
        sheet.append(["Cotton", 10, 100])
        output = BytesIO()
        workbook.save(output)
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={
                "document_type": "commercial_invoice",
                "confidence": 0.9,
                "fields": {},
                "field_evidence": {},
                "line_items": [],
            },
        ):
            result = build_excel_analysis(output.getvalue())
        self.assertEqual(result["category"], "commercial_invoice")
        self.assertEqual(result["document_ai"]["classification"]["template"], "tabular_document")
        self.assertEqual(result["document_ai"]["semantic"]["tables"][0]["rows"][0]["cells"][0]["text"], "Cotton")
        self.assertEqual(result["qwen"]["document_type"], "commercial_invoice")

    def test_excel_manifest_model_category_conflict_requires_review(self):
        workbook = Workbook()
        sheet = workbook.active
        for row in (
            ("提单号", "BL-7227"),
            ("集装箱号", "毛重(KG)", "皮重(KG)", "净重(KG)", "包数"),
            ("TEMU0000001", 20010, 10, 20000, 1000),
        ):
            sheet.append(row)
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        with patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "certificate_of_origin"},
        ):
            result = build_excel_analysis(output.getvalue())
        self.assertEqual(result["category"], "warehouse_manifest")
        self.assertEqual(result["validation"]["status"], "needs_review")
        self.assertIn(
            {"type": "conflict", "field": "category", "source": "qwen"},
            result["validation"]["issues"],
        )


if __name__ == "__main__":
    unittest.main()
