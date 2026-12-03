import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class PdfTextFirstPageTests(unittest.TestCase):
    def test_analysis_and_ai_read_only_first_page(self):
        from reportlab.pdfgen import canvas
        import docs_analysis.ai_analysis as ai_analysis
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
        analysis = pdf_analysis.analyze_pdf_shipping_document(content)
        self.assertEqual(analysis["page_count"], 2)
        self.assertEqual(analysis["category"], "bill_of_lading")
        self.assertEqual(analysis["fields"]["BL_NUMBER"], "BL-ONE")
        self.assertNotIn("BL-TWO", analysis["text"])
        message = ai_analysis.build_ai_messages("document.pdf", content, "en")[1]["content"]
        self.assertIn("BL-ONE", message)
        self.assertNotIn("BL-TWO", message)


@unittest.skipUnless(
    importlib.util.find_spec("cv2") and importlib.util.find_spec("pypdfium2")
    and importlib.util.find_spec("paddleocr"),
    "PDF OCR dependencies are installed in the OCR environment",
)
class PdfOcrFirstPageTests(unittest.TestCase):
    def test_worker_and_certificate_parser_only_read_first_page(self):
        from PIL import Image
        import coo_parser.parser
        import docs_analysis.paddleocr_worker as paddleocr_worker

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "document.pdf"
            output = Path(directory) / "result.json"
            first = Image.new("RGB", (100, 100), (255, 0, 0))
            second = Image.new("RGB", (100, 100), (0, 0, 255))
            first.save(source, "PDF", save_all=True, append_images=[second])
            self.assertEqual(len(coo_parser.parser.load_pages(str(source))), 1)

            class FakeOCR:
                calls = 0

                def predict(self, image):
                    self.calls += 1
                    return [{"rec_texts": ["FIRST"]}]

            for arguments in ([], ["--red"]):
                with self.subTest(arguments=arguments):
                    engine = FakeOCR()
                    with patch.object(paddleocr_worker, "PaddleOCR", return_value=engine), patch.object(
                        paddleocr_worker.sys, "argv",
                        ["worker", str(source), str(output), *arguments],
                    ):
                        paddleocr_worker.main()
                    self.assertEqual(engine.calls, 1)
                    result = json.loads(output.read_text(encoding="utf-8"))
                    self.assertEqual(result["lines" if arguments else "text"], ["FIRST"] if arguments else "FIRST")


if __name__ == "__main__":
    unittest.main()
