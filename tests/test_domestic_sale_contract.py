import io
import unittest

from pypdf import PdfReader
from pypdf.generic import ContentStream

from business_managers.contract_maker import domestic_sale_contract
from business_managers import goods_transfer, sale_invoice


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

    def test_foreign_currency_requires_valid_exchange_rate(self):
        for value in (None, "", "invalid", "0", "-1", "NaN", "Infinity"):
            for product in ("cotton", "sesame"):
                with self.subTest(value=value, product=product):
                    with self.assertRaises(domestic_sale_contract.SaleContractExchangeRateError):
                        domestic_sale_contract.build_sale_contract_context(
                            self.sale(product=product),
                            self.order(source_quotation_product=product, pricing_inputs={"fx_cny_per_usd": value}),
                        )

    def test_sale_exchange_rate_snapshot_takes_precedence(self):
        context = domestic_sale_contract.build_sale_contract_context(
            self.sale(fx_cny_per_usd="6.8"), self.order()
        )
        self.assertEqual(context["exchange_rate"], "6.8")
        self.assertEqual(context["unit_price_cny"], "5.1")

    def test_cotton_cny_sale_requires_exchange_rate(self):
        with self.assertRaises(domestic_sale_contract.SaleContractExchangeRateError):
            domestic_sale_contract.build_sale_contract_context(
                self.sale(currency="CNY", price_currency="CNY"),
                self.order(pricing_inputs={}),
            )

    def test_container_amounts_follow_contract_prices_and_rate_snapshots(self):
        order = self.order(supplier_price_usd_per_ton="1100")
        sales = [
            self.sale(fx_cny_per_usd="6.8", waybills=[{"bl_number": "BL-1"}]),
            self.sale(id=8, price_currency="CNY", currency="CNY", price_unit="MT",
                      unit_price="15000", waybills=[{"bl_number": "BL-1"}]),
            self.sale(id=9, waybills=[{"bl_number": "OTHER"}]),
        ]
        waybills = [{
            "BL_NUMBER": "BL-1",
            "warehouse_receipt": {"weight_unit": "MT", "containers": [
                {"container_number": "C1", "net_weight": "1"},
                {"container_number": "C2", "net_weight": None},
            ]},
        }]
        goods_transfer.add_container_contract_amounts(order, waybills, sales)
        first, missing = waybills[0]["warehouse_receipt"]["containers"]
        self.assertEqual(first["purchase_amount"], {"amount": "1100.00", "currency": "USD"})
        self.assertEqual(first["sales_amounts"]["7"], {"amount": "11243.58", "currency": "CNY"})
        self.assertEqual(first["sales_amounts"]["8"], {"amount": "15000.00", "currency": "CNY"})
        self.assertNotIn("9", first["sales_amounts"])
        self.assertEqual(missing["purchase_amount"], {"error": "invalid_weight"})
        self.assertEqual(missing["sales_amounts"]["7"], {"error": "invalid_weight"})

    def test_container_amounts_report_missing_contract_exchange_rate(self):
        waybills = [{
            "BL_NUMBER": "BL-1",
            "warehouse_receipt": {"weight_unit": "KG", "containers": [
                {"container_number": "C1", "net_weight": "1,000"},
            ]},
        }]
        goods_transfer.add_container_contract_amounts(
            self.order(supplier_price_usd_per_ton="bad", pricing_inputs={}),
            waybills, [self.sale()],
        )
        entry = waybills[0]["warehouse_receipt"]["containers"][0]
        self.assertEqual(entry["purchase_amount"], {"error": "invalid_price"})
        self.assertEqual(entry["sales_amounts"]["7"], {"error": "invalid_exchange_rate"})

    def test_non_cotton_cny_container_amount_needs_no_exchange_rate(self):
        waybills = [{
            "BL_NUMBER": "BL-1",
            "warehouse_receipt": {"weight_unit": "LB", "containers": [
                {"container_number": "C1", "net_weight": "100"},
            ]},
        }]
        goods_transfer.add_container_contract_amounts(
            self.order(source_quotation_product="sesame", supplier_price_usd_per_ton="1000", pricing_inputs={}),
            waybills,
            [self.sale(product="sesame", currency="CNY", price_currency="CNY",
                       price_unit="LB", unit_price="6")],
        )
        entry = waybills[0]["warehouse_receipt"]["containers"][0]
        self.assertEqual(entry["purchase_amount"], {"amount": "45.36", "currency": "USD"})
        self.assertEqual(entry["sales_amounts"]["7"], {"amount": "600.00", "currency": "CNY"})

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

    def test_sales_documents_use_full_receipt_and_adapt_non_cotton(self):
        sale = self.sale(
            product="sesame", currency="USD", price_currency="USC", price_unit="LB",
            unit_price="100", price_term=None, delivery_place=None, delivery_place_zh=None,
            buyer_short_name="BUY",
        )
        order = self.order(source_quotation_product="sesame", product="Sesame", package_unit="BAGS")
        waybill = {
            "BL_NUMBER": "BL-1", "BL_NET_WEIGHT": "1", "WEIGHT_UNIT": "MT", "PACK_UNIT": "BAGS",
            "PORT_OF_LOADING": "Port A", "PORT_OF_DISCHARGE": "Port B", "VESSEL": "Ship",
            "VOYAGE_NUMBER": "Ship Voyage",
        }
        receipt = {
            "weight_unit": "KG", "total_net_weight": "500", "total_gross_weight": "520",
            "total_package_count": "20", "containers": [
                {"container_number": "AAA", "net_weight": "300", "gross_weight": "312", "package_count": "12"},
                {"container_number": "BBB", "net_weight": "200", "gross_weight": "208", "package_count": "8"},
            ],
        }
        selected = [{"container_number": "AAA"}, {"container_number": "BBB"}]
        invoice, packing, weight, amount, currency = sale_invoice._render_documents(
            sale, order, waybill, receipt, selected, "INV-TEST-001", "2026-12-06"
        )
        self.assertEqual((weight, amount, currency), ("500", "1102.31", "USD"))
        invoice_text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(invoice)).pages)
        packing_text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(packing)).pages)
        self.assertIn("sesame", invoice_text)
        self.assertNotIn("AFRICAN RAW COTTON", invoice_text)
        self.assertNotIn("STAPLE:", invoice_text)
        self.assertIn("1,102.31", invoice_text)
        self.assertIn("BL-1", packing_text)
        self.assertIn("1000", packing_text)
        self.assertEqual(packing_text.count("Ship Voyage"), 1)
        self.assertNotIn("Ship Ship", packing_text)
        self.assertNotIn("AAA", packing_text)
        receipt["containers"].append({
            "container_number": "CCC", "net_weight": "100", "gross_weight": "105", "package_count": "5",
        })
        invoice, packing, weight, amount, _ = sale_invoice._render_documents(
            sale, order, waybill, receipt, selected, "INV-TEST-002", "2026-12-06"
        )
        self.assertEqual((weight, amount), ("500", "1102.31"))
        invoice_reader = PdfReader(io.BytesIO(invoice))
        invoice_text = " ".join(page.extract_text() or "" for page in invoice_reader.pages)
        packing_text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(packing)).pages)
        self.assertIn("800", invoice_text)
        self.assertIn("800", packing_text)
        self.assertRegex(packing_text, r"AAA\s+12\s+480\s+312")
        self.assertRegex(packing_text, r"BBB\s+8\s+320\s+208")
        self.assertIn("TOTAL", packing_text)
        self.assertIn("AAA", packing_text)
        self.assertIn("BBB", packing_text)
        self.assertNotIn("CCC", packing_text)
        positions = {}
        def capture(text, cm, tm, _font, _size):
            stripped = text.strip()
            if stripped:
                positions[stripped] = (cm[4] + tm[4], cm[5] + tm[5])
        invoice_reader.pages[0].extract_text(visitor_text=capture)
        self.assertAlmostEqual(positions["PRICE(USC/LB)"][0], positions["100"][0])
        self.assertAlmostEqual(positions["NET WEIGHT(KGS)"][0], positions["800"][0])
        self.assertAlmostEqual(positions["TOTAL AMOUNT(USD)"][0], positions["1,763.70"][0])
        self.assertAlmostEqual(positions["100"][1], positions["800"][1])
        self.assertAlmostEqual(positions["100"][1], positions["1,763.70"][1])
        operations = ContentStream(invoice_reader.pages[0].get_contents(), invoice_reader).operations
        self.assertFalse(any(operator in {b"l", b"re"} for _, operator in operations))
        for container in receipt["containers"]:
            container["package_count"] = "1"
        invoice, packing, _, _, _ = sale_invoice._render_documents(
            sale, order, waybill, receipt, selected, "INV-TEST-003", "2026-12-06"
        )
        invoice_text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(invoice)).pages)
        packing_text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(packing)).pages)
        self.assertIn("666.666", invoice_text)
        self.assertIn("666.666", packing_text)
        self.assertEqual(packing_text.count("333.333"), 2)
        receipt["containers"][2]["package_count"] = "0"
        with self.assertRaisesRegex(sale_invoice.SaleInvoiceError, "Invalid package count"):
            sale_invoice._render_documents(
                sale, order, waybill, receipt, selected, "INV-TEST-004", "2026-12-06"
            )

    def test_cotton_invoice_uses_same_cny_per_lb_pricing_as_contract(self):
        sale = self.sale(
            currency="USD", price_currency="USC", price_unit="LB",
            unit_price="75", buyer_short_name="BUY", price_term="EXW_BONDED",
            delivery_place="QINGDAO", delivery_place_zh="青岛",
        )
        order = self.order()
        waybill = {
            "BL_NUMBER": "BL-1", "BL_NET_WEIGHT": "1", "WEIGHT_UNIT": "MT",
            "PACK_UNIT": "BALES", "PORT_OF_LOADING": "Port A",
            "PORT_OF_DISCHARGE": "Port B", "VOYAGE_NUMBER": "Ship Voyage",
        }
        receipt = {
            "weight_unit": "KG", "total_net_weight": "1000",
            "total_gross_weight": "1020", "total_package_count": "20",
            "containers": [{
                "container_number": "AAA", "net_weight": "1000",
                "gross_weight": "1020", "package_count": "20",
            }],
        }
        invoice, _, weight, amount, currency = sale_invoice._render_documents(
            sale, order, waybill, receipt, [{"container_number": "AAA"}],
            "INV-COT-001", "2026-12-12",
        )
        text = " ".join(
            page.extract_text() or "" for page in PdfReader(io.BytesIO(invoice)).pages
        )
        self.assertEqual((weight, amount, currency), ("1000", "11739.62", "CNY"))
        self.assertIn("PRICE(CNY/LB)", text)
        self.assertIn("5.325", text)
        self.assertIn("TOTAL AMOUNT(CNY)", text)
        self.assertNotIn("USC/LB", text)
        self.assertNotIn("TOTAL AMOUNT(USD)", text)
        sale["fx_cny_per_usd"] = "6.8"
        invoice, _, _, snapshot_amount, _ = sale_invoice._render_documents(
            sale, order, waybill, receipt, [{"container_number": "AAA"}],
            "INV-COT-002", "2026-12-12",
        )
        snapshot_text = " ".join(
            page.extract_text() or "" for page in PdfReader(io.BytesIO(invoice)).pages
        )
        self.assertIn("5.1", snapshot_text)
        self.assertNotEqual(snapshot_amount, amount)


if __name__ == "__main__":
    unittest.main()
