import io
import unittest

from pypdf import PdfReader

from contract_maker import domestic_sale_contract


class DomesticSaleContractTests(unittest.TestCase):
    def sale(self, **changes):
        return {
            "id": 7,
            "seller_name": "Seller Ltd",
            "seller_address": "Seller Address",
            "seller_cny_bank_account": "CNY Bank Account",
            "buyer_name": "Buyer Ltd",
            "buyer_address": "Buyer Address",
            "product": "Cotton",
            "currency": "USD",
            "price_currency": "USC",
            "price_unit": "LB",
            "unit_price": "75",
            "quantity": "100",
            "quantity_unit": "MT",
            "delivery_date": "2027-01-10",
            "created_at": "2026-12-04 10:00:00",
            "seller_id": "default",
            "waybills": [{"bl_number": "BL-1", "quantity": "100", "quantity_unit": "MT"}],
            **changes,
        }

    def order(self, **changes):
        return {
            "source_quotation_product": "cotton",
            "crop_year": "2025/26",
            "length_mm": 29,
            "micronaire": 4.2,
            "strength_min": 28,
            "pricing_inputs": {"fx_cny_per_usd": "7.1"},
            **changes,
        }

    def test_cotton_sale_uses_bilingual_cotton_template(self):
        text = domestic_sale_contract.render_sale_contract_text(
            self.sale(),
            self.order(),
            {"company_name_zh": "卖方有限公司", "company_address_zh": "卖方中文地址"},
        )

        self.assertIn("SUDANESE COTTON SALES CONTRACT", text)
        self.assertIn("卖方有限公司", text)
        self.assertIn("100000.000 KGS".replace(".000", ""), text)
        self.assertIn("BL-1", text)
        self.assertIn("75", text)
        self.assertNotIn("芝麻购销合同", text)

    def test_price_terms_render_in_both_templates_with_selected_places(self):
        examples = (
            ("CIF", "CIF SHANGHAI", "成本、保险费加运费（CIF）上海"),
            ("EXW_BONDED", "EXW SHANGHAI BONDED WAREHOUSE", "仓库交货（EXW）上海保税仓库"),
            ("EXW_CLEARED", "EXW SHANGHAI AFTER CLEARANCE", "仓库交货（EXW）上海（清关后）"),
        )
        for term, english, chinese in examples:
            for product in ("cotton", "sesame"):
                with self.subTest(term=term, product=product):
                    sale = self.sale(
                        product=product, currency="CNY", price_currency="CNY",
                        price_unit="MT", unit_price="15000", price_term=term,
                        delivery_place="SHANGHAI", delivery_place_zh="上海",
                    )
                    text = domestic_sale_contract.render_sale_contract_text(
                        sale, self.order(source_quotation_product=product),
                    )
                    self.assertIn(english, text)
                    self.assertIn(chinese, text)
                    if product == "cotton":
                        self.assertNotIn("QINGDAO", text)

    def test_legacy_sale_does_not_invent_a_price_term(self):
        text = domestic_sale_contract.render_sale_contract_text(self.sale(), self.order())
        self.assertIn("PRICE TERM:\t—", text)

    def test_other_product_uses_domestic_sales_template(self):
        text = domestic_sale_contract.render_sale_contract_text(
            self.sale(
                product="Sesame",
                currency="CNY",
                price_currency="CNY",
                price_unit="MT",
                unit_price="15000",
            ),
            self.order(
                source_quotation_product="sesame",
                purity_percent=98,
                oil_percent=50,
                moisture_percent=7,
                ffa_percent=1.5,
                pricing_inputs={},
            ),
        )

        self.assertIn("芝麻购销合同", text)
        self.assertIn("货物名称及产地：芝麻", text)
        self.assertIn("15,000.00", text)
        self.assertIn("Purity: 98", text)
        self.assertNotIn("SUDANESE COTTON SALES CONTRACT", text)

    def test_cotton_sale_falls_back_to_average_strength(self):
        text = domestic_sale_contract.render_sale_contract_text(
            self.sale(),
            self.order(strength_min=None, strength_average=27),
        )

        self.assertIn("Strength:27 GPT MIN.", text)

    def test_contract_number_uses_product_buyer_and_date(self):
        context = domestic_sale_contract.build_sale_contract_context(
            self.sale(buyer_short_name="程驰"),
            self.order(),
        )

        self.assertEqual(context["contract_no"], "SC-COT-CC-20261204")

    def test_pdf_is_downloadable_and_contains_template_text(self):
        pdf = domestic_sale_contract.build_sale_contract_pdf(
            self.sale(),
            self.order(),
            {
                "company_name_zh": "卖方有限公司",
                "company_address_zh": "卖方中文地址",
            },
        )
        text = " ".join(
            page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
        )

        self.assertIn("SUDANESE COTTON SALES CONTRACT", text)
        self.assertIn("Seller Ltd", text)
        self.assertIn("卖方中文地址", text)
        self.assertIn("BL-1", text)


if __name__ == "__main__":
    unittest.main()
