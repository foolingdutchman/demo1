import unittest
from unittest.mock import patch

from business_managers import account_manager


class AccountManagerTests(unittest.TestCase):
    def test_account_balances_subtract_payments_and_receipts(self):
        orders = [
            {"id": 1, "product": "Cotton", "quantity_tons": "10",
             "supplier_price_usd_per_ton": "10", "total_amount_usd": "100"},
            {"id": 2, "product": "Cotton", "quantity_tons": "1",
             "supplier_price_usd_per_ton": "200", "total_amount_usd": "200"},
        ]
        sales = [
            {"id": 1, "product": "Cotton", "total_amount": "100", "currency": "USD",
             "quantity": "10", "quantity_unit": "MT",
             "waybills": [{"quantity": "6", "quantity_unit": "MT"}],
             "verified_delivered_weight_kg": "3000"},
            {"id": 2, "product": "Sesame", "total_amount": "800", "currency": "CNY",
             "quantity": "2", "quantity_unit": "MT", "waybills": [],
             "verified_delivered_weight_kg": "0"},
        ]
        waybills = [{
            "order_id": 1, "BL_NET_WEIGHT": "6000", "WEIGHT_UNIT": "KG",
            "warehouse_receipt": {"total_net_weight": "4000", "weight_unit": "KG"},
        }]
        payments = [
            {"amount": "250", "currency": "CNY", "exchange_rate": 7},
            {"amount": "50", "currency": "USD", "exchange_rate": 1},
            (3, 1, 0, "2026-01-01", 1, "payment.pdf", "700", "EUR", "7",
             "Seller", "Buyer", "2026-01-01", "2026-01-01", 1),
        ]
        receipts = [
            {"amount": "20", "currency": "USD"},
            (2, 1, 1, "2026-01-01", 2, "receipt.pdf", "100", "CNY",
             "Buyer", "Seller", "2026-01-01", "2026-01-01", 1),
        ]
        with patch.object(
            account_manager.db_manager, "get_recent_marketing_price",
            return_value={"price": "7"},
        ), patch.object(
            account_manager.db_manager, "list_orders", return_value=orders,
        ), patch.object(
            account_manager.sale_manager, "list_sales", return_value=sales,
        ), patch.object(
            account_manager.db_manager, "list_waybills", return_value=waybills,
        ), patch.object(
            account_manager.db_manager, "list_payments", return_value=payments,
        ), patch.object(
            account_manager.db_manager, "list_receipts", return_value=receipts,
        ):
            account = account_manager.list_accounts(1)[0]

        self.assertEqual(account["payable_amount"], "800.00")
        self.assertEqual(account["paid_amount"], "1,300.00")
        self.assertEqual(account["receivable_amount"], "1,260.00")
        self.assertEqual(account["received_amount"], "240.00")
        self.assertEqual(account["inventory_summary"], [{
            "product": "Cotton",
            "order_quantity_tons": "11.000",
            "order_amount_cny": "2,100.00",
            "waybill_quantity_tons": "6.000",
            "waybill_amount_cny": "420.00",
            "warehouse_quantity_tons": "4.000",
            "warehouse_amount_cny": "280.00",
        }])
        self.assertEqual(account["sales_summary"][0], {
            "product": "Cotton",
            "sales_quantity_tons": "10.000",
            "sales_amount_cny": "700.00",
            "fulfilled_quantity_tons": "6.000",
            "fulfilled_amount_cny": "420.00",
            "delivered_quantity_tons": "3.000",
            "delivered_amount_cny": "210.00",
        })


if __name__ == "__main__":
    unittest.main()
