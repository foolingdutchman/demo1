from pathlib import Path
import re

import business_managers.contract_maker.import_invoice as import_invoice
import business_managers.contract_maker.purchase_contract as purchase_contract


TEMPLATE_PATH = Path(__file__).resolve().parent.parent.parent / "templates" / "import_packinglist_template.md"


class PackingListGenerationError(ValueError):
    pass


class InvalidPackingListWeight(PackingListGenerationError):
    pass


def build_packinglist_context(order, waybill, username, profile, party_role="direct"):
    try:
        contract = purchase_contract.build_contract_context(order, username, profile, party_role)
    except purchase_contract.ContractGenerationError as error:
        raise PackingListGenerationError("Invalid packing list order data") from error

    def value(key):
        return " ".join(str(waybill.get(key) or "").split()) or "—"

    def weight(field):
        if value(field) == "—":
            return "—"
        try:
            kilograms = import_invoice.waybill_weight_tons(waybill, field) * 1000
        except import_invoice.InvalidInvoiceWeight as error:
            raise InvalidPackingListWeight("Invalid packing list weight") from error
        rendered = format(kilograms, "f")
        return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered

    return {
        **contract,
        "coo_invoice_date": value("COO_INVOICE_DATE"),
        "coo_invoice_no": value("COO_INOVICE_NUMBER"),
        "commodity": contract["product"],
        "port_of_discharge": value("PORT_OF_DISCHARGE"),
        "port_of_load": value("PORT_OF_LOADING"),
        "vessel_voyage_no": value("VOYAGE_NUMBER"),
        "bl_no": value("BL_NUMBER"),
        "package_unit": value("PACK_UNIT"),
        "pack_number": value("PACK_NUMBER"),
        "total_net_weight": weight("BL_NET_WEIGHT"),
        "total_gross_weight": weight("GROSS_WEIGHT"),
    }


def render_packinglist_text(order, waybill, username, profile, party_role="direct", template_text=None):
    try:
        template = template_text if template_text is not None else TEMPLATE_PATH.read_text(encoding="utf-8")
        result = template.format(**build_packinglist_context(order, waybill, username, profile, party_role)).strip()
    except OSError as error:
        raise PackingListGenerationError("Packing list template is unavailable") from error
    except (KeyError, ValueError) as error:
        if isinstance(error, PackingListGenerationError):
            raise
        raise PackingListGenerationError("Packing list template is invalid") from error
    if not result or re.search(r"\{[^{}]+\}", result):
        raise PackingListGenerationError("Packing list template is invalid")
    return result


def build_packinglist_pdf(order, waybill, username, profile, party_role="direct"):
    text = render_packinglist_text(order, waybill, username, profile, party_role)
    try:
        return import_invoice.build_document_pdf(text, "Packing List")
    except import_invoice.InvoiceGenerationError as error:
        raise PackingListGenerationError("Could not render packing list PDF") from error
