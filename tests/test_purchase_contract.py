import io
import unittest

from pypdf import PdfReader

import business_managers.contract_maker.purchase_contract as purchase_contract


class PurchaseContractTests(unittest.TestCase):
    def test_contract_uses_the_matching_product_specification(self):
        cases = (
            ("cotton", "Staple: 29mm", "Purity:"),
            ("sesame", "Purity: 98", "Staple:"),
            ("peanut", "Alfatoxin: 3", "Protein:"),
            ("peanut_meal", "Protein: 47", "Purity:"),
        )
        order = {
            "id": 12,
            "created_at": "2026-11-27 10:00:00",
            "quotation_date": "2026-11-27",
            "crop_year": "2024/25",
            "length_mm": 29,
            "micronaire": 4.2,
            "strength_min": 28,
            "purity_percent": 98,
            "oil_percent": 50,
            "moisture_percent": 7,
            "ffa_percent": 1.5,
            "aflatoxin_ppb": 3,
            "protein_percent": 47,
            "quantity_tons": 100,
            "supplier_price_usd_per_ton": 1000,
            "delivery_date": "2026-12-10",
        }

        for product_type, expected_spec, excluded_spec in cases:
            with self.subTest(product_type=product_type):
                order["product_type"] = product_type
                contract = purchase_contract.render_contract_text(
                    order, "buyer"
                )

                self.assertIn(expected_spec, contract)
                self.assertNotIn(excluded_spec, contract)
                self.assertIn("2024/25 Crop", contract)
                self.assertNotIn("{?", contract)
                self.assertNotIn("{purity}", contract)
                self.assertIn("Packing:\tIn —", contract)
                if product_type == "cotton":
                    self.assertIn("Special Conditions", contract)
                else:
                    self.assertNotIn("Special Conditions", contract)

    def test_contract_uses_pack_unit_in_template(self):
        order = {
            "id": 1,
            "quantity_tons": 10,
            "supplier_price_usd_per_ton": 1000,
            "package_unit": "BALES",
        }
        contract = purchase_contract.render_contract_text(order, "buyer")
        self.assertIn("Packing:\tIn BALES", contract)

    def test_contract_number_uses_product_supplier_and_date(self):
        order = {
            "id": 1,
            "created_at": "2026-11-27 10:00:00",
            "quantity_tons": 10,
            "supplier_price_usd_per_ton": 1000,
            "source_quotation_product": "cotton",
            "supplier_short_name": "TUHAMA",
            "supplier_company_name": "TUHAMA TRADING L.L.C",
        }

        context = purchase_contract.build_contract_context(order, "buyer")

        self.assertEqual(context["contract_no"], "PC-COT-TUH-20261127")

    def test_contract_pdf_renders_bold_and_signature(self):
        order = {
            "id": 1, "quantity_tons": 10, "supplier_price_usd_per_ton": 1000,
            "supplier_company_name": "Seller Ltd",
        }
        pdf = purchase_contract.build_contract_pdf(order, "Buyer Ltd")
        pages = PdfReader(io.BytesIO(pdf)).pages
        text = " ".join(page.extract_text() or "" for page in pages)
        self.assertIn("SALES CONTRACT", text)
        self.assertIn("Signature / Company Stamp", text)
        self.assertNotIn("**", text)
        self.assertIn(b"2 Tr", b"".join(page.get_contents().get_data() for page in pages))


if __name__ == "__main__":
    unittest.main()
