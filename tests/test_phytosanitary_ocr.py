import importlib.util
import unittest

from docs_analysis.phytosanitary_ocr import apply_red_certificate_number, red_text_image


class PhytosanitaryOcrTests(unittest.TestCase):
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
