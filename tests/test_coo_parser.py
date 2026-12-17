import importlib.util
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV is installed in the OCR environment")
class CooParserTests(unittest.TestCase):
    def test_v2_unlabelled_route_and_wrapped_goods_columns(self):
        import numpy as np
        from docs_analysis import coo_parser
        from docs_analysis.coo_parser.document import SUDAN_COO_V2

        region_text = {
            "transport": "4.Means of transport and route\nBY SEA\n24/05/2026\n"
                         "FOLK YANBU OP215E1MA\nPORT SUDAN-SUDAN\nQingdao-CHINA",
            "goods_table": "11. Net weight, quantity\nBILL OF LADING NO:\nPSN0116984\nDATED: 24/05/2026",
        }
        outputs = iter([
            *(region_text.get(name, "") for name in SUDAN_COO_V2),
            "6.Item\nnumber\n1", "7. Marks and packages\nNO.\n862\nBALES",
            "8. Number and kind of\npackages; description of goods\n8\nCONTAINERS\n"
            "COTTON BALES\nCOMPRESSED\nBILL OF LADING NO:\nPSN0116984\nDATED: 24/05/2026",
            "9. HS code\n(Six-digit\ncode)\n5201000001", "10. Origin\ncriterion\nWO",
            "11. Net weight, quantity\nGROSS WEIGHT\n174400.00 KGS\nNET WEIGHT\n174285.00 KGS",
            "12. Number.\ndate and value\nof invoice\nTUH-CTN\n14-2026\n24/05/2026",
        ])

        class FakeEngine:
            def recognize(self, crop):
                return [{"text": next(outputs)}]

        image = np.full((1000, 800, 3), 255, dtype=np.uint8)
        with patch.object(coo_parser, "rectify_document", return_value=(image, 1)), \
             patch.object(coo_parser, "preprocess", side_effect=lambda crop: crop):
            result = coo_parser.parse_sudan_coo(image, FakeEngine())
        transport = result["transport"]
        self.assertEqual(transport["bl_no"], "PSN0116984")
        self.assertEqual(transport["departure_date_raw"], "24/05/2026")
        self.assertEqual((transport["vessel"], transport["voyage_number"]), ("FOLK YANBU", "OP215E1MA"))
        self.assertEqual(transport["port_of_loading"], "PORT SUDAN-SUDAN")
        self.assertEqual(transport["port_of_discharge"], "Qingdao-CHINA")
        goods = result["goods"][0]
        self.assertEqual(goods["item_no"], "1")
        self.assertEqual((goods["package_number"], goods["package_unit"]), ("862", "BALES"))
        self.assertEqual((goods["gross_weight_raw"], goods["net_weight_raw"]), ("174400.00", "174285.00"))
        self.assertEqual((goods["invoice_no"], goods["invoice_date_raw"]), ("TUH-CTN 14-2026", "24/05/2026"))

    def test_incomplete_route_and_ambiguous_invoice_are_not_guessed(self):
        from docs_analysis import coo_parser
        self.assertFalse(coo_parser._sea_route("BY SEA\n24/05/2026\nFOLK YANBU OP215E1MA\nQingdao"))
        self.assertEqual(coo_parser._invoice_fields("TUH-CTN\n14-2026\n24/05/2026\n25/05/2026"), (None, None))

    def test_regions_and_columns_produce_structured_result(self):
        import numpy as np
        from docs_analysis import coo_parser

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
        from docs_analysis import coo_parser
        from docs_analysis.coo_parser.boundary_detector import rectify_document
        from docs_analysis.coo_parser.document import GOODS_COLUMNS, SUDAN_COO_V2
        from docs_analysis.coo_parser.parser import crop_region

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

    def test_v2_tracks_shifted_rules_inside_rectified_border(self):
        import numpy as np
        from docs_analysis import coo_parser

        image = np.full((1000, 800, 3), 255, dtype=np.uint8)
        image[:410, 416] = 0
        image[105, :416] = 0
        image[220, 416:] = 0
        image[410] = image[725] = 0
        image[725:, 320] = 0
        image[410:725, 208] = image[410:725, 412] = 0
        image[175, :120] = 0  # Short stroke, not a separator.
        crops = []

        class FakeEngine:
            def recognize(self, crop):
                crops.append(crop.shape[:2])
                return []

        with patch.object(coo_parser, "rectify_document", return_value=(image, 0.9)), \
             patch.object(coo_parser, "preprocess", side_effect=lambda crop: crop):
            result = coo_parser.parse_sudan_coo(image, FakeEngine())

        regions = dict(zip(result["raw_ocr_by_region"], crops))
        self.assertEqual(regions["certificate_header"], (220, 384))
        self.assertEqual(regions["exporter"], (105, 416))
        self.assertEqual(regions["producer"], (71, 416))
        self.assertEqual(regions["goods_table"], (315, 800))
        self.assertEqual(regions["exporter_declaration"], (275, 320))
        columns = dict(zip(result["goods"][0]["columns_raw"], crops[len(regions):]))
        self.assertEqual(columns["description"], (315, 204))

    def test_v2_boundary_failure_does_not_run_region_ocr(self):
        import numpy as np
        from docs_analysis import coo_parser

        class FakeEngine:
            def recognize(self, image):
                raise AssertionError("OCR should not run when boundary detection fails")

        with self.assertRaisesRegex(RuntimeError, "未能可靠检测 COO 外框"):
            coo_parser.parse_sudan_coo(np.full((900, 700, 3), 255, dtype=np.uint8), FakeEngine())

    def test_conflicting_matches_are_not_guessed(self):
        from docs_analysis import coo_parser
        self.assertIsNone(coo_parser._find(r"INV: ([A-Z0-9/]+)", "INV: ONE/1\nINV: TWO/2"))
