import unittest
from unittest.mock import patch

from docs_analysis import image_analysis, pdf_analysis
from docs_analysis.bill_of_lading_ocr import enrich_bill_of_lading


def page(*lines):
    return {"width": 1000, "height": 1000, "page": 1, "items": [
        {"text": text, "bbox": [x, y, x + width, y + 10]}
        for text, x, y, width in lines
    ]}


class BillRegionsTests(unittest.TestCase):
    def test_tight_rows_numeric_number_and_shipment_summary(self):
        layout = page(
            ("B/L No. 218455635", 820, 60, 150),
            ("Vessel (see clause 1 + 19)", 55, 245, 104), ("Voyage No.", 268, 245, 46),
            ("MAERSK PATRAS", 55, 253, 105), ("228N", 267, 252, 37),
            ("Port of Loading", 55, 276, 61), ("Port of Discharge", 266, 276, 70),
            ("Port Sudan", 55, 285, 63), ("Xingang", 265, 283, 51),
            ("Kind of Packages; Description of goods", 54, 316, 320), ("Weight", 691, 315, 31),
            ("849600.000 KGS", 694, 324, 119), ("36 containers said to contain 2160 BALES", 61, 338, 285),
            ("60 BALES 23600.000 KGS", 60, 400, 260),
        )
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\n60 BALES 23600.000 KGS")
        result = enrich_bill_of_lading(analysis, [layout])["waybill"]
        self.assertEqual(result["BL_NUMBER"], "218455635")
        self.assertEqual(result["VESSEL"], "MAERSK PATRAS")
        self.assertEqual(result["PORT_OF_DISCHARGE"], "Xingang")
        self.assertEqual(result["PACK_NUMBER"], "2160")
        self.assertEqual(result["GROSS_WEIGHT"], "849600.000")

    def test_dual_units_and_combined_voyage(self):
        layout = page(
            ("Vessel/Voy.No.", 40, 410, 87), ("ALAHMED/24708", 40, 425, 120),
            ("Gross weight", 723, 464, 85), ("100,200.00 (KGS)", 741, 475, 86),
            ("Net Weight:", 730, 490, 65), ("100,000.00 (KGS)", 740, 501, 88),
            ("TOTAL NO.OF BAGS:", 436, 512, 97), ("2000 BAGS", 566, 513, 50),
        )
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\nGROSS WEIGHT: 100.200 MTS")
        result = enrich_bill_of_lading(analysis, [layout])["waybill"]
        self.assertEqual((result["VESSEL"], result["VOYAGE_NUMBER"]), ("ALAHMED", "24708"))
        self.assertEqual((result["GROSS_WEIGHT"], result["BL_NET_WEIGHT"], result["WEIGHT_UNIT"]),
                         ("100,200.00", "100,000.00", "KGS"))
        self.assertEqual(result["PACK_NUMBER"], "2000")

    def test_conflicting_packages_preserve_bill_and_separate_dates(self):
        layout = page(
            ("DESCRIPTION", 474, 543, 131), ("2,400 BAGS OF PEANUT KERNELS", 384, 575, 221),
            ("FREIGHTPREPAID", 760, 630, 120), ("2063.00BAGS", 770, 657, 90),
            ("Ship on Board Date", 573, 834, 126), ("Place of Issue Date", 762, 834, 126),
            ("12/04/2024", 573, 860, 79), ("13/04/2024", 763, 859, 79),
        )
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\nBL NO: TEST1234\nBAGS 14")
        result = enrich_bill_of_lading(analysis, [layout])
        self.assertEqual(result["obl_parser"]["package_candidates"], ["2063 BAGS", "2400 BAGS"])
        self.assertEqual(result["waybill"]["BL_NUMBER"], "TEST1234")
        self.assertNotIn("PACK_NUMBER", result["fields"])
        self.assertEqual(result["waybill"]["DEPARTURE_DATE"], "12/04/2024")
        self.assertEqual(result["waybill"]["ISSUE_DATE"], "13/04/2024")

    def test_continuation_does_not_promote_container_weight_to_package_count(self):
        layout = page(
            ("NO AND KIND", 180, 340, 90), ("DESCRIPTION", 340, 340, 250),
            ("GROSS WEIGHT", 710, 340, 100), ("400 BAGS", 330, 375, 90),
            ("20040.000", 710, 375, 90), ("Continued on Next Sheet", 300, 650, 250),
        )
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\n400 BAGS 20040\nGROSS WEIGHT: 20040")
        result = enrich_bill_of_lading(analysis, [layout])
        for key in ("PACK_NUMBER", "GROSS_WEIGHT"):
            self.assertIn(key, result["obl_parser"]["withheld_fields"])
            self.assertFalse(result["waybill"][key])
            self.assertNotIn(key, result["fields"])

    def test_image_reordered_ports_and_separate_voyage(self):
        layout = page(
            ("Voyage #", 50, 50, 90), ("BL #:", 720, 50, 60),
            ("22001", 50, 65, 80), ("TEST1234", 720, 65, 100),
            ("Booking #", 720, 86, 100), ("BOOK999", 720, 101, 100),
            ("Port of Discharge", 50, 420, 160), ("Port of Loading", 330, 420, 140),
            ("Vessel", 620, 420, 80), ("QINGDAO", 50, 435, 100),
            ("PORT SUDAN", 330, 435, 110), ("SC PARMA", 620, 435, 100),
        )
        with patch.object(image_analysis, "extract_document_ocr_data", return_value={
            "text": "BILL OF LADING\nVoyage Number\nSHIPPER", "pages": [layout],
        }), patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={}):
            result = image_analysis.analyze_image_shipping_document("bill.jpg", b"", "en")
        for target in (result["waybill"], result["fields"]):
            self.assertEqual(target["BL_NUMBER"], "TEST1234")
            self.assertEqual(target["VOYAGE_NUMBER"], "22001")
            self.assertEqual(target["VESSEL"], "SC PARMA")
            self.assertEqual(target["PORT_OF_DISCHARGE"], "QINGDAO")
            self.assertEqual(target["PORT_OF_LOADING"], "PORT SUDAN")

    def test_pdf_uses_ocr_pixels_not_native_points(self):
        layout = page(
            ("BILL OF LADING", 50, 50, 200), ("B/L NO: TEST1234", 700, 50, 180),
            ("VesseWoyage Number:", 580, 200, 160), ("H ORCA 2614N", 580, 215, 150),
            ("Description of Goods", 320, 400, 240), ("Gross Weight", 760, 400, 100),
            ("110 BALES, COMPRESSED", 320, 440, 230), ("22100.000", 760, 440, 100),
            ("862 BALES OF COTTON", 320, 460, 230), ("22200.000", 760, 460, 100),
            ("NET WEIGHT: 174,285 KGS", 320, 480, 230),
        )
        with patch.object(pdf_analysis, "extract_pdf_text", return_value=(2, "")), \
             patch.object(pdf_analysis, "extract_pdf_document", return_value=[
                 {"width": 500, "height": 500, "page": 1, "items": []}
             ]), patch.object(image_analysis, "extract_document_ocr_data", return_value={
                 "text": "BILL OF LADING", "pages": [layout],
             }), patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={}):
            result = pdf_analysis.analyze_pdf_shipping_document(b"")
        self.assertEqual(result["waybill"]["VESSEL"], "H ORCA")
        self.assertEqual(result["waybill"]["VOYAGE_NUMBER"], "2614N")
        self.assertEqual(result["waybill"]["PACK_NUMBER"], "862")
        self.assertEqual(result["waybill"]["BL_NET_WEIGHT"], "174,285")
        self.assertNotIn("GROSS_WEIGHT", result["obl_parser"]["fields"])

    def test_conflicting_number_is_not_used_for_creation(self):
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\nBL NO: TEST1234")
        layout = page(("B/L NO.", 50, 400, 100), ("OTHER111", 50, 415, 100),
                      ("Booking #", 320, 400, 120), ("Shipper", 720, 400, 100))
        result = enrich_bill_of_lading(analysis, [layout])
        self.assertFalse(result["waybill"]["BL_NUMBER"])
        self.assertNotIn("BL_NUMBER", result["fields"])
        self.assertEqual(result["obl_parser"]["conflicting_fields"], ["BL_NUMBER"])

    def test_no_positions_keeps_generic_result(self):
        analysis = pdf_analysis.analyze_shipping_document_text("BILL OF LADING\nBL NO: TEST1234")
        result = enrich_bill_of_lading(analysis, [])
        self.assertEqual(result["waybill"]["BL_NUMBER"], "TEST1234")
        self.assertEqual(result["obl_parser"]["review_reason"], "insufficient_headings")
