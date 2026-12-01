import importlib.util
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV is installed in the OCR environment")
class CooParserTests(unittest.TestCase):
    def test_regions_and_columns_produce_structured_result(self):
        import numpy as np
        import coo_parser

        def items(text):
            return [{"text": text, "confidence": 0.9, "bbox": None}] if text else []

        outputs = iter(map(items, [
            "Certificate No: COO-123\nIssued in SUDAN",
            "EXPORTER", "PRODUCER", "CONSIGNEE",
            "B/L No: BL-123\nVessel Name/Voy. No: MV EXAMPLE 123N\nPort of loading: EXAMPLE PORT",
            "REMARKS", "TABLE", "DECLARATION", "CERTIFICATION", "VERIFICATION",
            "1", "MARKS", "5 CONTAINERS\nCOTTON\n600 BALES", "5201000001", "WO",
            "GWT: 101000 KGS\nNET: 100000 KGS", "INV: INV/123\nDATE: 11/5/2030",
        ]))

        class FakeEngine:
            def recognize(self, image):
                return next(outputs)

        with patch.object(coo_parser, "preprocess", side_effect=lambda image: image):
            result = coo_parser.parse_sudan_coo(
                np.zeros((400, 400, 3), dtype=np.uint8), FakeEngine(),
                template_name="sudan_coo_v1",
            )
        self.assertEqual(result["certificate"]["certificate_no"], "COO-123")
        self.assertEqual(result["transport"]["bl_no"], "BL-123")
        self.assertEqual(result["transport"]["vessel"], "MV EXAMPLE 123N")
        self.assertEqual(result["goods"][0]["invoice_no"], "INV/123")
        self.assertEqual(result["goods"][0]["invoice_date_raw"], "11/5/2030")
        self.assertEqual(result["goods"][0]["hs_code_raw"], "5201000001")
        self.assertEqual(result["goods"][0]["package_number"], "600")
        self.assertEqual(result["goods"][0]["package_unit"], "BALES")
        self.assertTrue(result["quality"]["review_required"])

    def test_v2_detects_boundary_and_uses_rectified_regions_and_columns(self):
        import cv2
        import numpy as np
        import coo_parser
        from coo_parser.boundary_detector import rectify_document
        from coo_parser.document import GOODS_COLUMNS, SUDAN_COO_V2
        from coo_parser.parser import crop_region

        image = np.full((900, 700, 3), 255, dtype=np.uint8)
        cv2.polylines(image, [np.array([[90, 60], [620, 85], [600, 830], [75, 810]])],
                      True, (0, 0, 0), 5)
        cv2.circle(image, (250, 450), 30, (0, 0, 0), -1)
        rectified, _ = rectify_document(image)
        crops = []

        class FakeEngine:
            def recognize(self, crop):
                crops.append(crop.copy())
                return []

        with patch.object(coo_parser, "preprocess", side_effect=lambda crop: crop):
            result = coo_parser.parse_sudan_coo(image, FakeEngine())

        self.assertEqual(result["template"], "sudan_coo_v2")
        expected_regions = [crop_region(rectified, box) for box in SUDAN_COO_V2.values()]
        table = crop_region(rectified, SUDAN_COO_V2["goods_table"])
        expected_columns = [crop_region(table, box) for box in GOODS_COLUMNS.values()]
        self.assertEqual(len(crops), len(expected_regions) + len(expected_columns))
        for actual, expected in zip(crops, expected_regions + expected_columns):
            np.testing.assert_array_equal(actual, expected)

    def test_v2_boundary_failure_does_not_run_region_ocr(self):
        import numpy as np
        import coo_parser

        class FakeEngine:
            def recognize(self, image):
                raise AssertionError("OCR should not run when boundary detection fails")

        with self.assertRaisesRegex(RuntimeError, "未能可靠检测 COO 外框"):
            coo_parser.parse_sudan_coo(np.full((900, 700, 3), 255, dtype=np.uint8), FakeEngine())

    def test_conflicting_matches_are_not_guessed(self):
        import coo_parser
        self.assertIsNone(coo_parser._find(r"INV: ([A-Z0-9/]+)", "INV: ONE/1\nINV: TWO/2"))
