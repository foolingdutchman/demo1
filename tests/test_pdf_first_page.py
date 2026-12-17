import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class PdfTextFirstPageTests(unittest.TestCase):
    def test_all_pdf_analysis_reads_only_first_page(self):
        from reportlab.pdfgen import canvas
        import docs_analysis.ai_analysis as ai_analysis
        import docs_analysis.image_analysis as image_analysis
        import docs_analysis.pdf_analysis as pdf_analysis

        output = io.BytesIO()
        document = canvas.Canvas(output)
        document.drawString(40, 750, "BILL OF LADING B/L No: BL-ONE FIRST PAGE")
        document.showPage()
        document.drawString(40, 750, "PHYTOSANITARY CERTIFICATE B/L No: BL-TWO")
        document.save()
        content = output.getvalue()

        pages, text = pdf_analysis.extract_pdf_text(content)
        self.assertEqual(pages, 2)
        self.assertIn("BL-ONE", text)
        self.assertNotIn("BL-TWO", text)
        first_page = pdf_analysis.extract_pdf_document(content)[0]
        with patch.object(image_analysis, "extract_document_ocr_data", return_value={
            "text": "BILL OF LADING B/L No: BL-ONE FIRST PAGE",
            "pages": [{**first_page, "layout_provider": "PP-StructureV3"}],
        }), patch(
            "docs_analysis.llm.ollama_client.analyze_document_with_qwen",
            return_value={"document_type": "bill_of_lading"},
        ):
            analysis = pdf_analysis.analyze_pdf_shipping_document(content)
        self.assertEqual(analysis["page_count"], 2)
        self.assertEqual(analysis["category"], "bill_of_lading")
        self.assertEqual(analysis["fields"]["BL_NUMBER"], "BL-ONE")
        self.assertNotIn("BL-TWO", analysis["text"])
        self.assertEqual(len(analysis["document_ai"]["layout"]["pages"]), 1)
        self.assertTrue(all(
            page["blocks"] for page in analysis["document_ai"]["layout"]["pages"]
        ))
        self.assertEqual(analysis["document_ai"]["ocr"]["average_confidence"], 1.0)
        self.assertTrue(all(
            item["source"] == "pdf_text"
            for item in analysis["document_ai"]["ocr"]["reading_order"]
        ))
        message = ai_analysis.build_ai_messages("document.pdf", content, "en")[1]["content"]
        self.assertIn("BL-ONE", message)
        self.assertNotIn("BL-TWO", message)


@unittest.skipUnless(
    importlib.util.find_spec("cv2") and importlib.util.find_spec("pypdfium2")
    and importlib.util.find_spec("paddleocr"),
    "PDF OCR dependencies are installed in the OCR environment",
)
class PdfOcrDocumentAiTests(unittest.TestCase):
    def test_worker_ocr_reads_only_first_pdf_page(self):
        from PIL import Image
        from docs_analysis.coo_parser import parser as coo_parser_parser
        import docs_analysis.paddleocr_worker as paddleocr_worker

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "document.pdf"
            output = Path(directory) / "result.json"
            first = Image.new("RGB", (100, 100), (255, 0, 0))
            second = Image.new("RGB", (100, 100), (0, 0, 255))
            first.save(source, "PDF", save_all=True, append_images=[second])
            self.assertEqual(len(coo_parser_parser.load_pages(str(source))), 1)

            class FakeOCR:
                calls = 0

                def predict(self, image):
                    self.calls += 1
                    return [{"rec_texts": ["FIRST"]}]

            class FakeResult:
                json = {"res": {
                    "width": 100, "height": 100,
                    "layout_det_res": {"boxes": [{
                        "label": "title", "coordinate": [1, 1, 50, 20], "score": .98,
                    }]},
                    "overall_ocr_res": {
                        "rec_texts": ["FIRST"], "rec_boxes": [[1, 1, 50, 20]],
                        "rec_scores": [.97],
                    },
                    "parsing_res_list": [{
                        "block_label": "title", "block_content": "FIRST",
                        "block_bbox": [1, 1, 50, 20], "block_id": 0, "block_order": 0,
                    }],
                    "table_res_list": [{
                        "pred_html": "<table><tr><td>Item</td><td>Qty</td></tr>"
                                     "<tr><td>Cotton</td><td>10</td></tr></table>",
                        "cell_box_list": [[1, 30, 40, 50], [40, 30, 70, 50],
                                          [1, 50, 40, 70], [40, 50, 70, 70]],
                        "table_ocr_pred": {
                            "rec_boxes": [[2, 30, 30, 50], [42, 30, 65, 50],
                                          [2, 50, 32, 70], [42, 50, 60, 70]],
                            "rec_scores": [.95, .96, .94, .93],
                        },
                    }],
                }}

            class FakeStructure:
                calls = 0

                def predict(self, image, **kwargs):
                    self.calls += 1
                    assert kwargs["use_ocr_results_with_table_cells"] is True
                    assert kwargs["use_e2e_wireless_table_rec_model"] is True
                    return [FakeResult()]

            for arguments in ([], ["--red"]):
                with self.subTest(arguments=arguments):
                    engine = FakeOCR()
                    structure = FakeStructure()
                    with patch.object(paddleocr_worker, "PaddleOCR", return_value=engine), \
                         patch.object(paddleocr_worker, "PPStructureV3", return_value=structure), \
                         patch.object(
                        paddleocr_worker.sys, "argv",
                        ["worker", str(source), str(output), *arguments],
                    ):
                        paddleocr_worker.main()
                    self.assertEqual(engine.calls, 1 if arguments else 0)
                    self.assertEqual(structure.calls, 0 if arguments else 1)
                    result = json.loads(output.read_text(encoding="utf-8"))
                    self.assertEqual(
                        result["lines" if arguments else "text"],
                        ["FIRST"] if arguments else "FIRST",
                    )
                    if not arguments:
                        self.assertEqual(len(result["pages"]), 1)
                        self.assertTrue(all(page["items"] for page in result["pages"]))
                        self.assertEqual(result["pages"][0]["layout_provider"], "PP-StructureV3")
                        self.assertEqual(result["pages"][0]["items"][0]["bbox"], [1, 1, 50, 20])
                        self.assertEqual(result["pages"][0]["blocks"][0]["role"], "title")
                        self.assertEqual(result["pages"][0]["tables"][0]["rows"][1]["cells"][0]["text"], "Cotton")
                        self.assertGreaterEqual(len(result["pages"][0]["review_crops"]), 1)
                        self.assertTrue(result["pages"][0]["review_crops"][0]["image_base64"])
                        self.assertAlmostEqual(
                            result["pages"][0]["tables"][0]["rows"][1]["cells"][1]["confidence"], .93,
                        )

    def test_structure_failure_uses_labeled_paddleocr_fallback(self):
        from PIL import Image
        import docs_analysis.paddleocr_worker as paddleocr_worker

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "document.png"
            output = Path(directory) / "result.json"
            Image.new("RGB", (100, 100), (255, 255, 255)).save(source)

            class FakeOCR:
                def predict(self, image):
                    return [{"rec_texts": ["FALLBACK"], "rec_scores": [.8],
                             "rec_boxes": [[1, 1, 40, 20]]}]

            with patch.object(
                paddleocr_worker, "PPStructureV3", side_effect=RuntimeError("layout failed"),
            ), patch.object(
                paddleocr_worker, "PaddleOCR", return_value=FakeOCR(),
            ), patch.object(
                paddleocr_worker.sys, "argv", ["worker", str(source), str(output)],
            ):
                paddleocr_worker.main()
            page = json.loads(output.read_text(encoding="utf-8"))["pages"][0]
            self.assertEqual(page["layout_provider"], "PaddleOCR")
            self.assertIn("layout failed", page["layout_error"])
            self.assertEqual(page["items"][0]["text"], "FALLBACK")


class PdfTextMergeTests(unittest.TestCase):
    def test_layout_text_keeps_table_rows_and_deduplicates_native_items(self):
        from docs_analysis.pdf_analysis import _layout_document_text, _merge_document_items

        ocr_items = [{
            "text": "BILL OF LADING",
            "bbox": [10, 10, 100, 25], "confidence": .9,
        }]
        native_items = [
            {"text": "BILL OF LADING", "bbox": [11, 11, 99, 24], "confidence": 1},
            {"text": "BL-123", "bbox": [10, 30, 80, 45], "confidence": 1},
        ]
        merged = _merge_document_items(ocr_items, native_items)
        self.assertEqual([item["text"] for item in merged], ["BILL OF LADING", "BL-123"])
        text = _layout_document_text({
            "blocks": [
                {"role": "title", "text": "BILL OF LADING", "reading_order": 0},
                {"role": "table", "text": "<table>...", "reading_order": 1},
            ],
            "tables": [{"rows": [
                {"cells": [{"text": "BL NUMBER"}, {"text": "BL-123"}]},
            ]}],
            "items": merged,
        })
        self.assertLess(text.index("BILL OF LADING"), text.index("BL NUMBER"))
        self.assertEqual(text.count("BL-123"), 2)


if __name__ == "__main__":
    unittest.main()
