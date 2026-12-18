from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape
from io import BytesIO
from pathlib import Path
import re
from business_managers import sale_manager

from reportlab.platypus import KeepTogether, SimpleDocTemplate, Spacer, Table, TableStyle

from business_managers.contract_maker.purchase_contract import (
    DOCUMENT_FONT,
    _DocumentParagraph,
    _contract_abbreviation,
    _contract_date_code,
    _contract_styles,
    _paragraph,
    BORDER,
    MARGIN,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    PALE_TEAL,
)


TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates"
WEIGHT_IN_KG = {
    "MT": Decimal("1000"),
    "KG": Decimal("1"),
    "LB": Decimal("0.45359237"),
}
PRODUCT_CONDITION_RE = re.compile(r"^\s*\{\?product==([A-Z_]+):\s*(.*?)\}\s*$")
PRODUCT_NAMES = {
    "cotton": "苏丹棉",
    "sesame": "芝麻",
    "peanut": "花生",
    "peanut_meal": "花生粕",
}


class SaleContractGenerationError(ValueError):
    pass


class SaleContractExchangeRateError(SaleContractGenerationError):
    pass


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise SaleContractGenerationError("Invalid contract value") from error
    if not number.is_finite() or number <= 0:
        raise SaleContractGenerationError("Contract values must be positive")
    return number


def _text(value, fallback="—"):
    if value is None:
        return fallback
    rendered = str(value).strip()
    return rendered or fallback


def _number(value, places=3):
    number = Decimal(str(value))
    rendered = f"{number:.{places}f}".rstrip("0").rstrip(".")
    return rendered or "0"


def _money(value):
    return format(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ",.2f")


def _money_chinese(value):
    amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    digits = "零壹贰叁肆伍陆柒捌玖"
    units = ("", "拾", "佰", "仟")
    big_units = ("", "万", "亿")
    integer, fraction = f"{amount:.2f}".split(".")
    groups = []
    for offset in range(0, len(integer), 4):
        groups.append(integer[max(0, len(integer) - offset - 4):len(integer) - offset])
    rendered = ""
    for group_index, group in enumerate(groups):
        section = ""
        zero = False
        for index, digit_text in enumerate(group):
            digit = int(digit_text)
            unit_index = len(group) - index - 1
            if digit:
                if zero:
                    section += digits[0]
                    zero = False
                section += digits[digit] + units[unit_index]
            else:
                zero = True
        section = section.rstrip(digits[0])
        if section:
            rendered = section + big_units[group_index] + rendered
    rendered = rendered or "零"
    cents = int(fraction)
    if not cents:
        return rendered + "元整"
    jiao, fen = divmod(cents, 10)
    decimal_part = (digits[jiao] + "角" if jiao else "")
    decimal_part += digits[fen] + "分" if fen else ""
    return rendered + "元" + decimal_part


def _is_cotton(product):
    normalized = str(product or "").strip().lower().replace("-", "_")
    return normalized == "cotton" or "棉" in normalized


def _product_type(sale, order):
    candidates = (
        sale.get("product"),
        order.get("source_quotation_product"),
        order.get("product_type"),
        order.get("product"),
    )
    for candidate in candidates:
        normalized = str(candidate or "").strip().lower().replace("-", "_")
        if normalized in {"cotton", "sesame", "peanut", "peanut_meal"}:
            return normalized
        for product, names in {
            "cotton": ("棉",),
            "sesame": ("芝麻",),
            "peanut_meal": ("花生粕",),
            "peanut": ("花生",),
        }.items():
            if any(name in str(candidate or "") for name in names):
                return product
    return ""


def _contract_prices_per_kg(sale, order):
    is_cotton = _product_type(sale, order) == "cotton"
    price_unit = sale.get("price_unit")
    if price_unit not in WEIGHT_IN_KG:
        raise SaleContractGenerationError("Unsupported contract unit")
    unit_price = _decimal(sale.get("unit_price"))
    price_currency = sale.get("price_currency") or sale.get("currency")
    pricing_inputs = order.get("pricing_inputs") or {}
    exchange_rate_value = sale.get("fx_cny_per_usd") or pricing_inputs.get("fx_cny_per_usd")
    try:
        exchange_rate = Decimal(str(exchange_rate_value)) if exchange_rate_value not in (None, "") else None
    except (InvalidOperation, ValueError, TypeError) as error:
        raise SaleContractExchangeRateError("Invalid exchange rate") from error
    if exchange_rate is not None and (not exchange_rate.is_finite() or exchange_rate <= 0):
        raise SaleContractExchangeRateError("Invalid exchange rate")

    if price_currency == "USC":
        usd_per_kg = unit_price / Decimal(100) / WEIGHT_IN_KG[price_unit]
    elif price_currency == "USD":
        usd_per_kg = unit_price / WEIGHT_IN_KG[price_unit]
    elif price_currency == "CNY":
        usd_per_kg = None
    else:
        raise SaleContractGenerationError("Unsupported contract currency")

    if price_currency == "CNY":
        cny_per_kg = unit_price / WEIGHT_IN_KG[price_unit]
    elif usd_per_kg is not None and exchange_rate is not None:
        cny_per_kg = usd_per_kg * exchange_rate
    else:
        cny_per_kg = None

    if cny_per_kg is None:
        raise SaleContractExchangeRateError("Exchange rate is required for the sales contract")
    if usd_per_kg is None:
        if cny_per_kg is None or exchange_rate is None:
            if is_cotton:
                raise SaleContractExchangeRateError("Exchange rate is required for the sales contract")
            usd_per_kg = Decimal(0)
        else:
            usd_per_kg = cny_per_kg / exchange_rate
    if exchange_rate is None and is_cotton and price_currency == "CNY":
        raise SaleContractExchangeRateError("Exchange rate is required for the sales contract")
    return cny_per_kg, usd_per_kg, exchange_rate


def build_sale_contract_context(sale, order, profile=None):
    profile = profile or {}
    product_type = _product_type(sale, order)
    is_cotton = product_type == "cotton"
    quantity_unit = sale.get("quantity_unit") or sale.get("price_unit")
    if quantity_unit not in WEIGHT_IN_KG:
        raise SaleContractGenerationError("Unsupported contract unit")
    quantity = _decimal(sale.get("quantity"))
    quantity_kg = quantity * WEIGHT_IN_KG[quantity_unit]
    cny_per_kg, usd_per_kg, exchange_rate = _contract_prices_per_kg(sale, order)
    cny_per_mt = cny_per_kg * WEIGHT_IN_KG["MT"]
    cny_total = cny_per_kg * quantity_kg
    seller_name = _text(sale.get("seller_name"))
    seller_address = _text(sale.get("seller_address"))
    try:
        price_term, price_term_chinese = sale_manager.format_price_term(
            sale.get("price_term"), sale.get("delivery_place"), sale.get("delivery_place_zh")
        )
    except ValueError as error:
        raise SaleContractGenerationError("Invalid sale price term") from error
    return {
        "contract_no": (
            f"SC-{_contract_abbreviation(product_type)}-"
            f"{_contract_abbreviation(sale.get('buyer_short_name') or sale.get('buyer_name'))}-"
            f"{_contract_date_code(sale.get('created_at'))}"
        ),
        "date": _text(sale.get("created_at"))[:10],
        "contract_date": _text(sale.get("created_at"))[:10],
        "seller_name": seller_name,
        "seller_name_chinese": _text(profile.get("company_name_zh"), seller_name),
        "seller_address": seller_address,
        "seller_address_chinese": _text(profile.get("company_address_zh"), seller_address),
        "seller_account": _text(sale.get("seller_cny_bank_account")),
        "seller_bank": _text(sale.get("seller_cny_bank_account")),
        "buyer_name": _text(sale.get("buyer_name")),
        "buyer_name_chinese": _text(sale.get("buyer_name")),
        "buyer_address": _text(sale.get("buyer_address")),
        "buyer_address_chinese": _text(sale.get("buyer_address")),
        "product_name": PRODUCT_NAMES.get(product_type, _text(sale.get("product"), "商品")),
        "product": (product_type or "OTHER").upper(),
        "crop_year": _text(order.get("crop_year")),
        "staple_length": _number(order.get("length_mm"), 1)
        if order.get("length_mm") not in (None, "") else "—",
        "mic": _number(order.get("micronaire"), 2)
        if order.get("micronaire") not in (None, "") else "—",
        "strength": _number(
            order.get("strength_min")
            if order.get("strength_min") not in (None, "")
            else order.get("strength_average"),
            2,
        )
        if order.get("strength_min") not in (None, "")
        or order.get("strength_average") not in (None, "")
        else "—",
        "purity": _number(order.get("purity_percent"), 2)
        if order.get("purity_percent") not in (None, "") else "—",
        "oil_content": _number(order.get("oil_percent"), 2)
        if order.get("oil_percent") not in (None, "") else "—",
        "moisture": _number(order.get("moisture_percent"), 2)
        if order.get("moisture_percent") not in (None, "") else "—",
        "ffa": _number(order.get("ffa_percent"), 2)
        if order.get("ffa_percent") not in (None, "") else "—",
        "alfatoxin": _number(order.get("aflatoxin_ppb"), 2)
        if order.get("aflatoxin_ppb") not in (None, "") else "—",
        "protein": _number(order.get("protein_percent"), 2)
        if order.get("protein_percent") not in (None, "") else "—",
        "quantity": _number(quantity_kg / WEIGHT_IN_KG["MT"] if not is_cotton else quantity_kg, 3),
        "quantity_lbs": _number(quantity_kg / WEIGHT_IN_KG["LB"], 2),
        "bl_no": ", ".join(item["bl_number"] for item in sale.get("waybills", [])) or "—",
        "unit_price_cny": _number(cny_per_kg * WEIGHT_IN_KG["LB"], 4),
        "unit_price_usd": _number(usd_per_kg * WEIGHT_IN_KG["LB"] * 100, 4),
        "exchange_rate": _number(exchange_rate, 4) if exchange_rate is not None else "—",
        "value_cny": _money(cny_total),
        "price": _money(cny_per_mt),
        "price_chinese": _money_chinese(cny_per_mt),
        "total_price": _money(cny_total),
        "total_price_chinese": _money_chinese(cny_total),
        "delivery_date": _text(sale.get("delivery_date")),
        "price_term": _text(price_term),
        "price_term_chinese": _text(price_term_chinese),
    }


def render_sale_contract_text(sale, order, profile=None):
    product_type = _product_type(sale, order)
    filename = (
        "domestic_sale_cotton_contract_template.md"
        if product_type == "cotton"
        else "domestic_sale_contract_template.md"
    )
    try:
        template = (TEMPLATE_DIR / filename).read_text(encoding="utf-8")
    except OSError as error:
        raise SaleContractGenerationError("Sales contract template is unavailable") from error
    values = build_sale_contract_context(sale, order, profile)
    lines = []
    for line in template.splitlines():
        condition = PRODUCT_CONDITION_RE.fullmatch(line)
        if condition is None:
            lines.append(line)
        elif condition.group(1) == values["product"]:
            lines.append(condition.group(2))
    try:
        rendered = "\n".join(lines).format(**values).strip()
    except (KeyError, ValueError) as error:
        raise SaleContractGenerationError("Sales contract template is invalid") from error
    if re.search(r"\{[^{}]+\}", rendered):
        raise SaleContractGenerationError("Sales contract contains unresolved fields")
    return rendered


def _sales_page_decorator(contract_no):
    def decorate(canvas, document):
        canvas.saveState()
        canvas.setStrokeColor("#000000")
        canvas.setLineWidth(0.6)
        canvas.line(MARGIN, PAGE_HEIGHT - 26, PAGE_WIDTH - MARGIN, PAGE_HEIGHT - 26)
        canvas.setFont(DOCUMENT_FONT, 7.5)
        canvas.setFillColor("#000000")
        canvas.drawString(MARGIN, 22, f"SALES CONTRACT  |  {contract_no}")
        canvas.drawRightString(PAGE_WIDTH - MARGIN, 22, f"Page {document.page}")
        canvas.restoreState()

    return decorate


def _bilingual_paragraph(primary, localized, styles):
    if localized and localized != primary:
        return _DocumentParagraph(
            f"{escape(primary).replace(chr(10), '<br/>')}"
            f"<br/>{escape(localized).replace(chr(10), '<br/>')}",
            styles,
        )
    return _paragraph(primary, styles)


def _sale_contract_flowables(text, styles, context):
    lines = text.splitlines()
    flowables = [_paragraph(lines[0], styles["title"])]
    if len(lines) > 1 and "合同" in lines[1] and "Contract" not in lines[1]:
        flowables.append(_paragraph(lines[1], styles["title"]))
    metadata = Table([[
        _paragraph("CONTRACT NO. / 合同号", styles["party_label"]),
        _paragraph(context["contract_no"], styles["party_value"]),
        _paragraph("DATE / 日期", styles["party_label"]),
        _paragraph(context["date"], styles["party_value"]),
    ]], colWidths=[82, 150, 72, 90])
    metadata.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PALE_TEAL),
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    parties = Table([
        [
            _paragraph("SELLER / 卖方", styles["party_label"]),
            _DocumentParagraph(
                (
                    f"<b>{escape(context['seller_name'])}</b>"
                    f"<br/>{escape(context['seller_name_chinese'])}"
                    if context["seller_name_chinese"] != context["seller_name"]
                    else escape(context["seller_name"])
                ),
                styles["party_value"],
            ),
        ],
        [
            _paragraph("ADD. / 地址", styles["party_label"]),
            _bilingual_paragraph(
                context["seller_address"],
                context["seller_address_chinese"],
                styles["party_value"],
            ),
        ],
        [
            _paragraph("BUYER / 买方", styles["party_label"]),
            _paragraph(context["buyer_name"], styles["party_value"]),
        ],
        [
            _paragraph("ADD. / 地址", styles["party_label"]),
            _bilingual_paragraph(
                context["buyer_address"],
                context["buyer_address_chinese"],
                styles["party_value"],
            ),
        ],
    ], colWidths=[82, 312])
    parties.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (0, -1), PALE_TEAL),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    flowables.extend([metadata, Spacer(1, 12), parties, Spacer(1, 12)])

    in_body = False
    header_prefixes = (
        "Contract No.", "合同号", "Place of Issue", "卖方", "Seller:",
        "地址", "Address:", "买方", "Buyer:", "签约日期", "签约地",
        "SUDANESE COTTON", "苏丹棉购销合同",
    )
    for raw in lines[1:]:
        stripped = raw.strip()
        if not stripped:
            flowables.append(Spacer(1, 3))
            continue
        if stripped.startswith(header_prefixes):
            continue
        if stripped.startswith("For and on behalf of"):
            break
        if re.match(r"^1\.", stripped) or stripped.startswith("根据《") or stripped.startswith("This contract is"):
            in_body = True
        if not in_body:
            continue
        if re.match(r"^\d+\.", stripped):
            flowables.append(_paragraph(stripped, styles["clause"]))
        elif re.match(r"^[•]", stripped):
            flowables.append(_paragraph(stripped, styles["subclause"]))
        else:
            flowables.append(_paragraph(stripped, styles["body"]))

    seller_label = _DocumentParagraph(
        f"<b>Seller / 卖方</b><br/>{escape(context['seller_name_chinese'])}",
        styles["signature_label"],
    )
    buyer_label = _DocumentParagraph(
        f"<b>Buyer / 买方</b><br/>{escape(context['buyer_name_chinese'])}",
        styles["signature_label"],
    )
    signature = Table([
        [seller_label, buyer_label],
        [Spacer(1, 34), Spacer(1, 34)],
        [
            _paragraph("Authorised Signature / 授权签署", styles["meta"]),
            _paragraph("Authorised Signature / 授权签署", styles["meta"]),
        ],
    ], colWidths=[197, 197])
    signature.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
        ("LINEBELOW", (0, 1), (0, 1), 0.35, BORDER),
        ("LINEBELOW", (1, 1), (1, 1), 0.35, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    flowables.extend([Spacer(1, 14), KeepTogether([signature])])
    return flowables


def build_sale_contract_pdf(sale, order, profile=None):
    context = build_sale_contract_context(sale, order, profile)
    text = render_sale_contract_text(sale, order, profile)
    styles = _contract_styles(DOCUMENT_FONT)
    text = text.replace("\uf06c", "•")
    pdf = BytesIO()
    document = SimpleDocTemplate(
        pdf,
        pagesize=(PAGE_WIDTH, PAGE_HEIGHT),
        rightMargin=MARGIN,
        leftMargin=MARGIN,
        topMargin=36,
        bottomMargin=38,
        title=f"Sales Contract {context['contract_no']}",
        author=context["seller_name"],
    )
    page_decorator = _sales_page_decorator(context["contract_no"])
    document.build(
        _sale_contract_flowables(text, styles, context),
        onFirstPage=page_decorator,
        onLaterPages=page_decorator,
    )
    return pdf.getvalue()
