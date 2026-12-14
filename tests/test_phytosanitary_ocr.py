import importlib.util
import unittest

from docs_analysis.phytosanitary_ocr import (
    apply_red_certificate_number, enrich_phytosanitary_certificate,
    parse_phytosanitary_document, red_text_image,
)


class PhytosanitaryOcrTests(unittest.TestCase):
    def test_conflicting_manifest_requires_manual_binding(self):
        analysis = enrich_phytosanitary_certificate(
            {"fields": {"BL_NUMBER": "BL-123", "certificate_number": "BLACK-999"}},
            {"lines": ["NO: 0168122"], "phyto_parser": {
                "template": "sudan_phyto_v1",
                "raw_ocr_by_region": {"certificate_header": "NO: 0168122 / PQ"},
                "fields": {"bl_no": "BL-456"},
            }},
        )
        self.assertNotIn("BL_NUMBER", analysis["fields"])
        self.assertEqual(analysis["phyto_parser"]["conflicting_fields"], ["BL_NUMBER"])
        self.assertEqual(analysis["fields"]["certificate_number"], "0168122/PQ")

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV is installed in the OCR environment")
    def test_rectified_regions_separate_manifest_goods_and_red_id_from_logo(self):
        import cv2
        import numpy as np

        image = np.full((1200, 900, 3), 255, dtype=np.uint8)
        cv2.rectangle(image, (50, 100), (850, 1100), (0, 0, 0), 3)
        cv2.line(image, (50, 370), (420, 370), (0, 0, 0), 2)
        cv2.rectangle(image, (730, 150), (800, 220), (0, 0, 255), -1)
        cv2.rectangle(image, (450, 390), (470, 400), (0, 0, 255), -1)
        outputs = iter([
            "Exporter", "Importer", "H ORCA 2614N", "B/L.NO.PZU600010603",
            "Phytosanitary Certificate\nNO:0166561/PQ", "QINGDAO", "CHINA",
            "Sudan", "N.W 100,000 KGS\nG.W 100,660 KGS", "550 BALES",
            "Gossypium spp", "COTTON", "Exam & Fum\n05/05/2026", "Declaration",
            "PORT SUDAN\n06/05/2026", "Stamp",
        ])

        class Engine:
            def recognize(self, crop):
                text = next(outputs, None)
                if text is None:
                    self.mask = crop
                    text = "NO:0166561"
                return [{"text": text}]

        engine = Engine()
        result = parse_phytosanitary_document(image, engine)
        self.assertLess(engine.mask.shape[0], 70)
        self.assertTrue(np.any(engine.mask == 0))
        analysis = enrich_phytosanitary_certificate({"fields": {}}, result)
        self.assertEqual(analysis["fields"], {"BL_NUMBER": "PZU600010603", "certificate_number": "0166561/PQ"})
        parser = analysis["phyto_parser"]
        self.assertAlmostEqual(parser["regions"]["manifest"][1], .27, delta=.005)
        fields = parser["fields"]
        self.assertEqual((fields["net_weight_kg"], fields["gross_weight_kg"]), ("100,000", "100,660"))
        self.assertEqual((fields["package_number"], fields["package_unit"]), ("550", "BALES"))
        self.assertEqual((fields["treatment_date_raw"], fields["issue_date_raw"]), ("05/05/2026", "06/05/2026"))
        self.assertEqual(parser["raw_ocr_by_region"]["importer"], "Importer")

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV is installed in the OCR environment")
    def test_missing_border_retains_full_page_red_pass(self):
        import numpy as np
        from unittest.mock import Mock

        image = np.full((700, 500, 3), 255, dtype=np.uint8)
        image[50:60, 250:300] = (0, 0, 255)
        engine = Mock()
        engine.recognize.return_value = [{"text": "NO:123456"}]
        result = parse_phytosanitary_document(image, engine)
        self.assertIsNone(result["phyto_parser"]["template"])
        self.assertEqual(result["lines"], ["NO:123456"])
        self.assertEqual(engine.recognize.call_args.args[0].shape, image.shape)

    def test_only_unique_red_number_is_applied(self):
        for lines, expected, status in (
            (["No: PHY-456", "PHY-456"], "PHY-456", "recognized"),
            (["NOVA-123"], "NOVA-123", "recognized"),
            ([], None, "missing"),
            (["PHY-456", "PHY-789"], None, "ambiguous"),
            (["2026-12-03", "STAMP"], None, "missing"),
        ):
            with self.subTest(lines=lines):
                analysis = {"fields": {"certificate_number": "BLACK-999"}}
                apply_red_certificate_number(analysis, lines)
                self.assertEqual(analysis["fields"].get("certificate_number"), expected)
                self.assertEqual(analysis["red_certificate_status"], status)

    def test_preserves_black_suffix_of_red_number(self):
        analysis = apply_red_certificate_number(
            {"fields": {}, "text": "Phytosanitary Certificate\nNO:0123456/PQ"},
            ["NO: 0123456"],
        )
        self.assertEqual(analysis["fields"]["certificate_number"], "0123456/PQ")
        self.assertEqual(analysis["red_certificate_status"], "recognized")

    def test_ambiguous_suffix_is_not_guessed(self):
        analysis = apply_red_certificate_number(
            {"fields": {}, "text": "NO:12345/PQ\nNO:12345/XX"}, ["NO:12345"]
        )
        self.assertNotIn("certificate_number", analysis["fields"])
        self.assertEqual(analysis["red_certificate_status"], "ambiguous")

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV is installed in the OCR environment")
    def test_red_mask_excludes_black_and_blue_ink(self):
        import numpy as np

        image = np.full((20, 30, 3), 255, dtype=np.uint8)
        image[1:5, 1:5] = (0, 0, 255)
        image[6:10, 1:5] = (0, 0, 0)
        image[11:15, 1:5] = (255, 0, 0)
        filtered = red_text_image(image)
        self.assertEqual(filtered[2, 2].tolist(), [0, 0, 0])
        self.assertEqual(filtered[7, 2].tolist(), [255, 255, 255])
        self.assertEqual(filtered[12, 2].tolist(), [255, 255, 255])
        self.assertIsNone(red_text_image(np.full((10, 10, 3), 255, dtype=np.uint8)))


if __name__ == "__main__":
    unittest.main()
