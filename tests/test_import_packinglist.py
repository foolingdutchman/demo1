import io
import unittest
from unittest.mock import patch

from pypdf import PdfReader

import business_managers.contract_maker.import_packinglist as import_packinglist
import business_managers.contract_maker.import_invoice as import_invoice


class ImportPackingListTests(unittest.TestCase):
    def setUp(self):
        self.order = {
            "id": 42, "created_at": "2026-11-05 10:00:00",
            "quantity_tons": 200, "supplier_price_usd_per_ton": 1150,
            "supplier_quote_basis": "CIF", "source_quotation_product": "cotton",
            "supplier_short_name": "Seller",
            "supplier_company_name": "Seller Ltd", "supplier_address": "Seller address",
            "intermediary_short_name": "Middle",
            "intermediary_company_name": "Middle Ltd", "intermediary_address": "Middle address",
        }
        self.waybill = {
            "BL_NUMBER": "BL/42", "BL_NET_WEIGHT": "100.25", "GROSS_WEIGHT": "110.5",
            "WEIGHT_UNIT": "MT", "PACK_UNIT": "BALES", "PACK_NUMBER": "500",
            "PORT_OF_DISCHARGE": "QINGDAO", "PORT_OF_LOADING": "PORT SUDAN",
            "VOYAGE_NUMBER": "SHIP 01", "COO_INOVICE_NUMBER": "INV/42",
            "COO_INVOICE_DATE": "11/5/2026",
        }
        self.profile = {"company_name": "Buyer Ltd", "company_address": "Buyer address"}

    def test_selected_waybill_values_and_weights_in_pdf(self):
        context = import_packinglist.build_packinglist_context(
            self.order, self.waybill, "buyer", self.profile
        )
        self.assertEqual((context["total_net_weight"], context["total_gross_weight"]), ("100250", "110500"))
        with patch.object(import_invoice, "Table", wraps=import_invoice.Table) as tables:
            pdf = import_packinglist.build_packinglist_pdf(self.order, self.waybill, "buyer", self.profile)
        self.assertEqual(len(tables.call_args_list), 2)
        weight_rows = tables.call_args_list[1].args[0]
        self.assertEqual([[cell.getPlainText() for cell in row] for row in weight_rows], [
            ["B/L No.", "BALES", "Net Wight (KGS)", "Gross Weight (KGS)"],
            ["BL/42", "500", "100250", "110500"],
        ])
        text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
        for expected in (
            "Packing List", "PC-COT-SEL-20261105", "11/5/2026", "INV/42", "Seller Ltd", "Buyer Ltd",
            "COTTON", "QINGDAO", "PORT SUDAN", "SHIP 01", "BL/42", "BALES", "500", "100250", "110500",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("{", text)
        self.assertNotIn("**", text)
        self.assertNotIn("<style>", text)
        self.assertIn(b"2 Tr", b"".join(
            page.get_contents().get_data() for page in PdfReader(io.BytesIO(pdf)).pages
        ))

    def test_parties_missing_values_and_unit_validation(self):
        for role, seller, buyer in (
            ("supplier_intermediary", "Seller Ltd", "Middle Ltd"),
            ("intermediary_user", "Middle Ltd", "Buyer Ltd"),
        ):
            context = import_packinglist.build_packinglist_context(
                self.order, {**self.waybill, "BL_NET_WEIGHT": "1,200", "GROSS_WEIGHT": "", "WEIGHT_UNIT": "KGS"},
                "buyer", self.profile, role,
            )
            self.assertEqual((context["seller"], context["buyer"]), (seller, buyer))
            self.assertEqual((context["total_net_weight"], context["total_gross_weight"]), ("1200", "—"))
        for change in (
            {"WEIGHT_UNIT": ""}, {"WEIGHT_UNIT": "LB"}, {"GROSS_WEIGHT": "invalid"},
        ):
            with self.subTest(change=change), self.assertRaises(import_packinglist.InvalidPackingListWeight):
                import_packinglist.build_packinglist_context(
                    self.order, {**self.waybill, **change}, "buyer", self.profile
                )
        empty = import_packinglist.build_packinglist_context(
            self.order, {"BL_NUMBER": "BL/42"}, "buyer", self.profile
        )
        self.assertEqual((empty["total_net_weight"], empty["total_gross_weight"]), ("—", "—"))

    def test_template_is_used_and_invalid_template_is_reported(self):
        text = import_packinglist.render_packinglist_text(
            self.order, self.waybill, "buyer", self.profile,
            template_text="Custom {commodity}: {bl_no} {total_gross_weight}",
        )
        self.assertEqual(text, "Custom COTTON: BL/42 110500")
        with self.assertRaises(import_packinglist.PackingListGenerationError):
            import_packinglist.render_packinglist_text(
                self.order, self.waybill, "buyer", self.profile, template_text="{unknown_field}"
            )
