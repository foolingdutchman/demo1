import unittest
from unittest.mock import patch
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from pypdf import PdfWriter
import docs_analysis.image_analysis as image_analysis
import docs_analysis.pdf_analysis as pdf_analysis


def certificate_result():
    return {"pages": [{
        "document_type": "CERTIFICATE_OF_ORIGIN",
        "certificate": {"certificate_no": "COO-123", "country": "SUDAN"},
        "transport": {
            "bl_no": "BL-123", "vessel": "MV EXAMPLE 123N",
            "port_of_loading": "EXAMPLE PORT", "port_of_discharge": "QINGDAO",
            "departure_date_raw": "01/02/2030",
        },
        "goods": [{
            "invoice_no": "INV/123", "invoice_date_raw": "11/5/2030",
            "net_weight_raw": "100,000", "gross_weight_raw": "101,000",
            "hs_code_raw": "5201000001",
        }],
        "quality": {"review_required": True},
        "raw_ocr_by_region": {"transport": "raw OCR"},
        "ocr_items_by_region": {},
    }]}


class CooIntegrationTests(unittest.TestCase):
    def test_address_block_does_not_conflict_with_bill_number_in_goods(self):
        address = "BLOCK58BUILDING63OFFICE11"
        goods = "COMPRESSED BILLOF LADING NO: BL-123 DATED: 11/5/2030"
        pages = [{"items": [], "tables": [{"rows": [
            {"cells": [{"text": address}]}, {"cells": [{"text": goods}]},
        ]}]}]
        self.assertNotIn("BL_NUMBER", pdf_analysis._split_line_field_candidates(address))
        self.assertEqual(pdf_analysis._table_field_candidates(pages)["BL_NUMBER"], "BL-123")
        analysis = pdf_analysis.analyze_shipping_document_text(
            f"CERTIFICATE OF ORIGIN\n{address}\n{goods}", pages
        )
        result = pdf_analysis.enrich_origin_certificate(analysis, certificate_result())
        self.assertEqual(result["fields"]["BL_NUMBER"], "BL-123")
        self.assertNotIn("BL_NUMBER", result["coo_parser"]["conflicting_fields"])

    def test_column_weights_and_route_survive_full_text_headers(self):
        result = certificate_result()
        page = result["pages"][0]
        page["transport"].update(vessel="FOLK YANBU", voyage_number="OP215E1MA")
        page["goods"][0].update(marks_raw="862\nBALES", description_raw="8\nCONTAINERS\nCOTTON BALES")
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN\n11. Net weight, quantity"),
            result,
        )
        fields = analysis["fields"]
        self.assertEqual(fields["BL_NET_WEIGHT"], "100,000")
        self.assertEqual((fields["VESSEL"], fields["VOYAGE_NUMBER"]), ("FOLK YANBU", "OP215E1MA"))
        self.assertEqual((fields["PACK_NUMBER"], fields["PACK_UNIT"]), ("862", "BALES"))
        page["goods"][0]["description_raw"] = "865 BALES"
        fields = pdf_analysis.enrich_origin_certificate({"fields": {}}, result)["fields"]
        self.assertNotIn("PACK_NUMBER", fields)
        self.assertNotIn("PACK_UNIT", fields)

    def test_ocr_worker_uses_project_environment_and_package_root(self):
        project = Path(image_analysis.__file__).resolve().parent.parent
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            Path(command[4]).write_text(json.dumps({"lines": ["PHY-123"]}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stderr=b"")

        with patch.object(Path, "is_file", return_value=True), \
             patch.object(image_analysis.subprocess, "run", side_effect=run):
            self.assertEqual(image_analysis.extract_red_document_text(b"image", ".png"), ["PHY-123"])
        command, options = calls[0]
        self.assertEqual(Path(command[0]), project / ".venv-ocr" / "Scripts" / "python.exe")
        self.assertEqual(command[1:3], ["-m", "docs_analysis.paddleocr_worker"])
        self.assertEqual(command[-1], "--red")
        self.assertEqual(options["cwd"], project)
        self.assertEqual(
            options["timeout"],
            image_analysis.ocr_timeout_seconds(command[-1] == "--coo"),
        )

    def test_image_origin_uses_parser_and_preserves_structured_results(self):
        with patch.object(image_analysis, "extract_document_ocr_text", return_value="CERTIFICATE OF ORIGIN"), \
             patch.object(image_analysis, "extract_coo_document", return_value=certificate_result()) as parser, \
             patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen",
                   return_value={"document_type": "certificate_of_origin"}):
            result = image_analysis.analyze_image_shipping_document("origin.png", b"image", "en")
        parser.assert_called_once_with(b"image", ".png")
        self.assertEqual(result["fields"]["BL_NUMBER"], "BL-123")
        self.assertEqual(result["fields"]["COO_INOVICE_NUMBER"], "INV/123")
        self.assertEqual(result["fields"]["COO_INVOICE_DATE"], "11/5/2030")
        self.assertEqual(result["fields"]["VOYAGE_NUMBER"], "MV EXAMPLE 123N")
        self.assertEqual(result["fields"]["WEIGHT_UNIT"], "KGS")
        self.assertEqual(result["coo_parser"]["pages"][0]["goods"][0]["hs_code_raw"], "5201000001")

    def test_disagreeing_fields_are_not_used_for_waybill(self):
        analysis = pdf_analysis.analyze_shipping_document_text(
            "CERTIFICATE OF ORIGIN\nB/L No: BL-OTHER\nINV: DIFF/123\nDATE: 01/01/2030"
        )
        result = pdf_analysis.enrich_origin_certificate(analysis, certificate_result())
        self.assertNotIn("BL_NUMBER", result["fields"])
        self.assertNotIn("COO_INOVICE_NUMBER", result["fields"])
        self.assertEqual(result["coo_parser"]["conflicting_fields"], [
            "BL_NUMBER", "COO_INOVICE_NUMBER", "COO_INVOICE_DATE"
        ])

    def test_text_pdf_origin_also_uses_parser(self):
        output = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(output)
        with patch.object(pdf_analysis, "extract_pdf_text", return_value=(
            1, "CERTIFICATE OF ORIGIN with sufficient searchable text"
        )), patch.object(image_analysis, "extract_document_ocr_data", return_value={
            "text": "CERTIFICATE OF ORIGIN with sufficient searchable text",
            "pages": [{"page": 1, "items": [], "layout_provider": "PP-StructureV3"}],
        }), patch.object(image_analysis, "extract_coo_document", return_value=certificate_result()) as parser, \
             patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen",
                   return_value={"document_type": "certificate_of_origin"}):
            result = pdf_analysis.analyze_pdf_shipping_document(output.getvalue())
        parser.assert_called_once_with(output.getvalue(), ".pdf")
        self.assertEqual(result["fields"]["BL_NUMBER"], "BL-123")
        self.assertEqual(result["text_source"], "text_and_pp_structure")

    def test_multiple_pages_with_different_bill_numbers_do_not_choose_one(self):
        result = certificate_result()
        second = certificate_result()["pages"][0]
        second["transport"]["bl_no"] = "BL-OTHER"
        result["pages"].append(second)
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN"), result
        )
        self.assertNotIn("BL_NUMBER", analysis["fields"])
        self.assertIn("BL_NUMBER", analysis["coo_parser"]["conflicting_fields"])
        self.assertEqual(len(analysis["coo_parser"]["pages"]), 2)

    def test_description_packages_populate_fields_and_ignore_container_count_and_header(self):
        result = certificate_result()
        result["pages"][0]["goods"][0]["description_raw"] = (
            "8. Number and kind of packages\n5 CONTAINERS\nCOTTON\n600 BALES"
        )
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text(
                "CERTIFICATE OF ORIGIN\n7. Marks and packages\n8. Number and kind"
            ), result
        )
        self.assertEqual(analysis["fields"]["PACK_NUMBER"], "600")
        self.assertEqual(analysis["fields"]["PACK_UNIT"], "BALES")

    def test_structured_package_fields_and_conflicting_descriptions(self):
        result = certificate_result()
        goods = result["pages"][0]["goods"][0]
        goods.update(package_number="600", package_unit="BALES")
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN"), result
        )
        self.assertEqual((analysis["fields"]["PACK_NUMBER"], analysis["fields"]["PACK_UNIT"]), ("600", "BALES"))

        goods["description_raw"] = "600 BALES\n200 BAGS"
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN"), result
        )
        self.assertNotIn("PACK_NUMBER", analysis["fields"])
        self.assertNotIn("PACK_UNIT", analysis["fields"])
        self.assertTrue({"PACK_NUMBER", "PACK_UNIT"} <= set(analysis["coo_parser"]["conflicting_fields"]))

    def test_package_conflicts_do_not_mix_quantity_and_unit(self):
        result = certificate_result()
        result["pages"][0]["goods"][0]["description_raw"] = "600 BALES"
        analysis = pdf_analysis.enrich_origin_certificate(
            pdf_analysis.analyze_shipping_document_text(
                "CERTIFICATE OF ORIGIN\nNo. of packages: 500 BALES"
            ), result
        )
        self.assertNotIn("PACK_NUMBER", analysis["fields"])
        self.assertNotIn("PACK_UNIT", analysis["fields"])
        self.assertTrue({"PACK_NUMBER", "PACK_UNIT"} <= set(analysis["coo_parser"]["conflicting_fields"]))

    def test_failed_or_invalid_parser_does_not_report_success(self):
        with patch.object(image_analysis, "extract_document_ocr_text", return_value="CERTIFICATE OF ORIGIN"), \
             patch.object(image_analysis, "extract_coo_document", side_effect=RuntimeError("parser failed")):
            with self.assertRaisesRegex(RuntimeError, "parser failed"):
                image_analysis.analyze_image_shipping_document("origin.png", b"image", "en")
        with self.assertRaisesRegex(ValueError, "no pages"):
            pdf_analysis.enrich_origin_certificate(
                pdf_analysis.analyze_shipping_document_text("CERTIFICATE OF ORIGIN"), {"pages": []}
            )
