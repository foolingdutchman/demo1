import json
import unittest

from business_managers import sale_manager


class OrderSalesProfitTests(unittest.TestCase):
    def setUp(self):
        self.pricing = {
            "direct_buyer_bid_cny_per_ton": "", "buyer_bid_vat_inclusive": "true",
            "domestic_benchmark_cny_per_ton": "15000", "benchmark_vat_inclusive": "true",
            "quality_discount_cny_per_ton": "500", "quality_discount_basis": "gross",
            "domestic_sales_vat_percent": "10", "fx_cny_per_usd": "7",
            "duty_percent": "10", "import_vat_percent": "10",
            "import_vat_recoverable_percent": "50", "quota_cost_cny_per_ton": "1000",
            "quota_recoverable_vat_cny_per_ton": "0",
            "other_nonrecoverable_cost_cny_per_ton": "500",
            "other_recoverable_vat_cny_per_ton": "0", "target_profit_cny_per_ton": "300",
            "supplier_quote_usd_per_ton": "1000", "supplier_quote_basis": "CIF",
            "ocean_freight_usd_per_ton": "100", "insurance_usd_per_ton": "20",
            "other_cif_cost_usd_per_ton": "30", "quantity_tons": "10",
        }
        self.order = {
            "quantity_tons": 10, "supplier_price_usd_per_ton": 1000,
            "supplier_quote_basis": "CIF", "pricing_inputs": self.pricing,
        }
        self.sale = {
            "id": 1, "price_term": "CIF", "currency": "USD", "price_currency": "USD",
            "price_unit": "MT", "unit_price": "1200", "quantity": "10", "quantity_unit": "MT",
        }

    def test_cif_and_bonded_purchase_terms(self):
        for sale_term, basis, per_ton in (
            ("CIF", "CIF", 1400), ("CIF", "FOB", 700),
            ("EXW_BONDED", "CIF", 900), ("EXW_BONDED", "FOB", 200),
        ):
            with self.subTest(sale_term=sale_term, basis=basis):
                order = {**self.order, "supplier_quote_basis": basis}
                sale = {**self.sale, "price_term": sale_term}
                result = sale_manager.calculate_order_sales_profit(order, [sale])
                self.assertEqual(result["sold_profit_cny"], per_ton * 10)
                self.assertEqual(result["remaining_profit_cny"], 0)

    def test_cleared_uses_existing_tax_model_and_actual_sale_price(self):
        pricing = {**self.pricing, "supplier_quote_basis": "FOB"}
        order = {**self.order, "supplier_quote_basis": "FOB", "pricing_inputs": pricing}
        sale = {**self.sale, "price_term": "EXW_CLEARED", "currency": "CNY",
                "price_currency": "CNY", "unit_price": "16500"}
        result = sale_manager.calculate_order_sales_profit(order, [sale])
        cif_cny = 1150 * 7
        expected = 16500 / 1.1 - cif_cny * (1 + 0.1 + 0.1 * 1.1 * 0.5) - 1000 - 500
        self.assertAlmostEqual(result["sold_profit_cny"], expected * 10)
        pricing["buyer_bid_vat_inclusive"] = "false"
        result = sale_manager.calculate_order_sales_profit(order, [sale])
        self.assertAlmostEqual(result["sold_profit_cny"], (expected + 1500) * 10)

    def test_separate_overrides_apply_to_freight_exchange_rate_and_tax(self):
        order = {
            **self.order, "supplier_quote_basis": "FOB",
            "pricing_inputs": {**self.pricing, "supplier_quote_basis": "FOB"},
            "sales_profit_inputs": {"fx_cny_per_usd": "8", "ocean_freight_usd_per_ton": "200",
                                    "duty_percent": "20"},
        }
        cif = sale_manager.calculate_order_sales_profit(order, [self.sale])
        self.assertEqual(cif["total_profit_cny"], 0)
        sale = {**self.sale, "price_term": "EXW_CLEARED", "currency": "CNY",
                "price_currency": "CNY", "unit_price": "16500"}
        cleared = sale_manager.calculate_order_sales_profit(order, [sale])
        cif_cny = (1000 + 200 + 20 + 30) * 8
        expected = 16500 / 1.1 - cif_cny * (1 + 0.2 + 0.1 * 1.2 * 0.5) - 1000 - 500
        self.assertAlmostEqual(cleared["total_profit_cny"], expected * 10)
        self.assertEqual(order["pricing_inputs"]["fx_cny_per_usd"], "7")
        order["pricing_inputs"]["domestic_benchmark_cny_per_ton"] = ""
        without_benchmark = sale_manager.calculate_order_sales_profit(order, [sale])
        self.assertAlmostEqual(without_benchmark["total_profit_cny"], expected * 10)

    def test_mixed_sales_units_and_latest_sale_forecast(self):
        sales = [
            {**self.sale, "id": 3, "price_term": "EXW_BONDED", "currency": "CNY",
             "price_currency": "CNY", "unit_price": "9000", "quantity": "2000",
             "quantity_unit": "KG"},
            {**self.sale, "id": 1, "price_currency": "USC", "price_unit": "LB",
             "unit_price": "100", "quantity": "1000", "quantity_unit": "LB"},
        ]
        result = sale_manager.calculate_order_sales_profit(self.order, sales)
        sold = 2 + 0.45359237
        realized = 2 * 1500 + (1000 - 1000 * 0.45359237) * 7
        self.assertAlmostEqual(result["sold_quantity_tons"], sold)
        self.assertAlmostEqual(result["sold_profit_cny"], realized)
        self.assertAlmostEqual(result["remaining_profit_cny"], (10 - sold) * 1500)
        self.assertAlmostEqual(result["total_profit_cny"], realized + (10 - sold) * 1500)
        self.assertEqual(result["latest_sale_id"], 3)

    def test_missing_data_and_oversold(self):
        self.assertIsNone(sale_manager.calculate_order_sales_profit(self.order, []))
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            self.order, [{**self.sale, "price_term": None}]), {"error": "missing_term"})
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            {**self.order, "pricing_inputs": {}}, [self.sale]), {"error": "missing_fx"})
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            {**self.order, "supplier_quote_basis": "FOB",
             "pricing_inputs": {"fx_cny_per_usd": "7"}}, [self.sale]),
            {"error": "invalid_pricing"})
        result = sale_manager.calculate_order_sales_profit(
            self.order, [{**self.sale, "quantity": "12"}])
        self.assertEqual(result["sold_profit_cny"], 16800)
        self.assertEqual(result["remaining_quantity_tons"], 0)
        self.assertEqual(result["total_profit_cny"], 16800)
        self.assertEqual(result["quantity_source"], "order")

    def test_waybill_and_receipt_weights_are_allocated_per_sale(self):
        sales = [
            {**self.sale, "id": 1, "quantity": "30"},
            {**self.sale, "id": 2, "quantity": "25", "unit_price": "1300"},
        ]
        bills = [
            {"BL_NUMBER": "A", "BL_NET_WEIGHT": "100,000", "WEIGHT_UNIT": "KGS",
             "WAREHOUSE_RECEIPT_JSON": json.dumps({"total_net_weight": "98", "weight_unit": "MT"})},
            {"BL_NUMBER": "B", "BL_NET_WEIGHT": "20", "WEIGHT_UNIT": "T",
             "WAREHOUSE_RECEIPT_JSON": None},
        ]
        allocations = [
            {"sale_id": 1, "BL_NUMBER": "A", "quantity": "30", "quantity_unit": "MT"},
            {"sale_id": 2, "BL_NUMBER": "A", "quantity": "20000", "quantity_unit": "KG"},
            {"sale_id": 2, "BL_NUMBER": "B", "quantity": "5", "quantity_unit": "MT"},
        ]
        result = sale_manager.calculate_order_sales_profit(self.order, sales, bills, allocations)
        self.assertEqual(result["quantity_source"], "waybills")
        self.assertAlmostEqual(result["sold_quantity_tons"], 54)
        self.assertAlmostEqual(result["remaining_quantity_tons"], 64)
        self.assertAlmostEqual(result["sold_profit_cny"], 29.4 * 1400 + 24.6 * 2100)
        self.assertAlmostEqual(result["remaining_profit_cny"], 64 * 2100)
        self.assertAlmostEqual(result["total_profit_cny"], 29.4 * 1400 + 88.6 * 2100)

    def test_weight_fallback_overallocation_and_invalid_data(self):
        sales = [{**self.sale, "id": 1, "quantity": "6"},
                 {**self.sale, "id": 2, "quantity": "6", "unit_price": "1300"}]
        bill = {"BL_NUMBER": "A", "BL_NET_WEIGHT": None, "WEIGHT_UNIT": None,
                "WAREHOUSE_RECEIPT_JSON": json.dumps({"total_net_weight": "10", "weight_unit": "MT"})}
        allocations = [
            {"sale_id": sale["id"], "BL_NUMBER": "A", "quantity": "6", "quantity_unit": "MT"}
            for sale in sales
        ]
        result = sale_manager.calculate_order_sales_profit(self.order, sales, [bill], allocations)
        self.assertEqual(result["sold_quantity_tons"], 10)
        self.assertEqual(result["remaining_quantity_tons"], 0)
        self.assertEqual(result["sold_profit_cny"], 5 * 1400 + 5 * 2100)
        invalid_bill = {**bill, "WAREHOUSE_RECEIPT_JSON": '{"total_net_weight": ""}'}
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            self.order, sales, [invalid_bill], allocations), {"error": "invalid_weight"})
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            self.order, sales, [{**bill, "WAREHOUSE_RECEIPT_JSON": None}], allocations),
            {"error": "invalid_weight"})
        self.assertEqual(sale_manager.calculate_order_sales_profit(
            self.order, sales, [bill], allocations[:1]), {"error": "invalid_allocations"})


if __name__ == "__main__":
    unittest.main()
