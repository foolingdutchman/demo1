import io
import unittest

from pypdf import PdfReader

import business_managers.contract_maker.import_invoice as import_invoice
import business_managers.contract_maker.purchase_contract as purchase_contract
from reportlab.lib.styles import ParagraphStyle


class ImportInvoiceTests(unittest.TestCase):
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
            "BL_NUMBER": "BL/42", "BL_NET_WEIGHT": "100,123.45", "WEIGHT_UNIT": "KGS",
            "PACK_UNIT": "BALES", "VOYAGE_NUMBER": "SHIP 01",
            "COO_INOVICE_NUMBER": "INV/42", "COO_INVOICE_DATE": "11/5/2026",
        }
        self.profile = {"company_name": "Buyer Ltd", "company_address": "Buyer address"}

    def test_selected_waybill_fills_template_and_pdf(self):
        context = import_invoice.build_invoice_context(
            self.order, self.waybill, "buyer", self.profile
        )
        self.assertEqual(context["quantity"], "100.12345")
        self.assertEqual(context["total_amount"], "115,141.97")
        self.assertEqual(context["unit_price"], "52.1631845851")
        self.assertEqual(context["unit_price_currency"], "USC/LB")
        self.assertEqual(context["quantity_unit"], "MT")
        pdf = import_invoice.build_invoice_pdf(self.order, self.waybill, "buyer", self.profile)
        text = " ".join(
            page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
        )
        for expected in ("Commercial Invoice", "BL/42", "INV/42", "SHIP 01", "BALES",
                         "100.12345", "115,141.97", "Seller Ltd", "Buyer Ltd",
                         "52.1631845851", "USC/LB", "TOTAL AMOUNT (USD)", "100% T/T IN ADVANCE."):
            self.assertIn(expected, text)
        self.assertNotIn("{quantity}", text)
        self.assertNotIn("**", text)
        self.assertNotIn("<style>", text)
        self.assertIn(b"2 Tr", b"".join(
            page.get_contents().get_data() for page in PdfReader(io.BytesIO(pdf)).pages
        ))
        rounded = import_invoice.build_invoice_context(
            {**self.order, "supplier_price_usd_per_ton": 2204.62},
            self.waybill, "buyer", self.profile,
        )
        self.assertEqual(rounded["unit_price"], "100")

    def test_non_cotton_unit_price_remains_usd_per_tonne(self):
        order = {**self.order, "source_quotation_product": "sesame"}
        context = import_invoice.build_invoice_context(order, self.waybill, "buyer", self.profile)
        self.assertEqual(context["unit_price"], "1150")
        self.assertEqual(context["unit_price_currency"], "USD/MT")
        self.assertEqual(context["total_amount"], "115,141.97")
        text = " ".join(
            page.extract_text() or ""
            for page in PdfReader(io.BytesIO(
                import_invoice.build_invoice_pdf(order, self.waybill, "buyer", self.profile)
            )).pages
        )
        self.assertIn("USD/MT", text)
        self.assertIn("TOTAL AMOUNT (USD)", text)
        self.assertNotIn("USC/LB", text)

    def test_intermediary_parties_and_missing_weight(self):
        for role, seller, buyer, contract_no in (
            ("supplier_intermediary", "Seller Ltd", "Middle Ltd", "PC-COT-SEL-20261105"),
            ("intermediary_user", "Middle Ltd", "Buyer Ltd", "PC-COT-MID-20261105"),
        ):
            context = import_invoice.build_invoice_context(
                self.order, {**self.waybill, "BL_NET_WEIGHT": "2.5", "WEIGHT_UNIT": "MT"},
                "buyer", self.profile, role,
            )
            self.assertEqual((context["seller"], context["buyer"]), (seller, buyer))
            self.assertEqual(context["contract_no"], contract_no)
            self.assertEqual(context["total_amount"], "2,875.00")
        for change in (
            {"WEIGHT_UNIT": ""}, {"WEIGHT_UNIT": "LB"}, {"BL_NET_WEIGHT": ""},
            {"BL_NET_WEIGHT": "0"}, {"BL_NET_WEIGHT": "1,23"},
        ):
            with self.subTest(change=change), self.assertRaises(import_invoice.InvalidInvoiceWeight):
                import_invoice.build_invoice_context(
                    self.order, {**self.waybill, **change}, "buyer", self.profile
                )

    def test_template_changes_are_rendered_and_missing_fields_are_visible(self):
        text = import_invoice.render_invoice_text(
            self.order, {**self.waybill, "COO_INOVICE_NUMBER": ""},
            "buyer", self.profile,
            template_text="Invoice {coo_invoice_no} for {bl_no}\nCUSTOM {quantity}",
        )
        self.assertIn("Invoice — for BL/42", text)
        self.assertIn("CUSTOM 100.12345", text)
        with self.assertRaises(import_invoice.InvoiceGenerationError):
            import_invoice.render_invoice_text(
                self.order, self.waybill, "buyer", self.profile, template_text="{unknown_field}"
            )

    def test_inline_bold_escapes_text_and_preserves_unmatched_markers(self):
        paragraph = purchase_contract._document_paragraph(
            "plain **\u4e2d\u6587** end",
            ParagraphStyle("TestBold", fontName=purchase_contract.DOCUMENT_FONT),
        )
        self.assertEqual(
            [(fragment.text, fragment.fontName) for fragment in paragraph.frags],
            [("plain ", purchase_contract.DOCUMENT_FONT),
             ("\u4e2d\u6587", purchase_contract.BOLD_DOCUMENT_FONT),
             (" end", purchase_contract.DOCUMENT_FONT)],
        )
        pdf = import_invoice.build_document_pdf(
            "**Heading**\nplain <tag> **bold 中文 & text** end **unmatched",
            "Test",
        )
        page = PdfReader(io.BytesIO(pdf)).pages[0]
        text = page.extract_text()
        self.assertIn("plain <tag> bold", text)
        self.assertIn("& text end **unmatched", text)
        self.assertIn(b"2 Tr", page.get_contents().get_data())
        self.assertIn(b"0 Tr", page.get_contents().get_data())
