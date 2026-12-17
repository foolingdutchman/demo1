from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
import re


class ReceiptAnalysisError(ValueError):
    pass


def validate_receipt_fields(
    fields, default_exchange_rate=None, include_exchange_rate=False
):
    try:
        amount = Decimal(fields["amount"])
        receipt_date = date.fromisoformat(fields["receipt_date"])
    except (InvalidOperation, ValueError, KeyError) as error:
        raise ReceiptAnalysisError("Invalid receipt date or amount") from error
    currency = fields["currency"].strip().upper()
    payer = fields["payer"].strip()
    payee = fields["payee"].strip()
    if amount <= 0 or receipt_date.isoformat() != fields["receipt_date"]:
        raise ReceiptAnalysisError("Invalid receipt date or amount")
    if currency not in {"CNY", "USD", "EUR", "GBP", "JPY"} or not payer or not payee:
        raise ReceiptAnalysisError("Invalid receipt currency or party")
    payment = {
        "receipt_date": fields["receipt_date"],
        "amount": format(amount, "f"),
        "currency": currency,
        "payer": payer,
        "payee": payee,
    }
    if not include_exchange_rate:
        return payment
    exchange_rate_text = str(fields.get("exchange_rate") or "").strip()
    try:
        if currency == "USD":
            exchange_rate = Decimal(1)
        elif exchange_rate_text:
            exchange_rate = Decimal(exchange_rate_text)
        elif currency == "CNY" and default_exchange_rate is not None:
            exchange_rate = Decimal(str(default_exchange_rate))
        else:
            exchange_rate = None
    except InvalidOperation as error:
        raise ReceiptAnalysisError("Invalid receipt exchange rate") from error
    if currency == "CNY" and exchange_rate is None:
        raise ReceiptAnalysisError("CNY exchange rate is required")
    if exchange_rate is not None and (
        not exchange_rate.is_finite() or exchange_rate <= 0
    ):
        raise ReceiptAnalysisError("Invalid receipt exchange rate")
    payment["exchange_rate"] = (
        format(exchange_rate, "f") if exchange_rate is not None else None
    )
    return payment


def _clean(value):
    return re.sub(r"\s+", " ", str(value or "").strip())


def _labeled(text, labels):
    pattern = "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
    for match in re.finditer(rf"(?im)^(?:{pattern})[ \t]*:?[ \t]*(?:\n)?(?=([^\r\n;；]+))", text):
        value = _clean(match[1])
        if re.match(r"^(?:[收付]款[方人账帐]|账户|账号|开户行|户名|全称|交易|金额|payer\b|payee\b|details\b|bank\b|address\b|country/market\b)", value, re.I):
            continue
        if re.search(r"[^\W\d_]", value) and not re.search(r"\d{7}", value):
            return value
    return ""


def _table_fields(items):
    cells = [(item["text"].strip(), item["bbox"]) for item in items if item.get("bbox")]
    roles = [(label, box) for label, box in cells if label in ("付款方", "收款方", "付款人", "收款人")]
    fields = []
    for label, box in cells:
        if label not in ("户名", "全称", "账户户名") and not re.fullmatch(r"(?:转账)?金额[（(]小写[）)]", label):
            continue
        height = max(1, box[3] - box[1])
        # A party heading can span the name, account number and bank rows.
        if "金额" in label:
            key = "交易金额"
        else:
            nearby = [(b[0], role) for role, b in roles
                      if b[0] < box[0] and abs(b[1] - box[1]) <= 5 * height]
            if not nearby:
                continue
            key = max(nearby)[1]
        row = [(b[0], b[1], value) for value, b in cells
               if b[0] >= box[2] and b[1] < box[3] and b[3] > box[1]]
        if not row:
            continue
        left, _, value = min(row)
        if label == "全称":
            parts = sorted((y, part) for x, y, part in row if x - left < height)
            value = "".join(part for _, part in parts)
        fields.append(f"{key}：{value}")
    return fields


_CURRENCIES = {"人民币": "CNY", "RMB": "CNY", "美元": "USD", "美金": "USD",
               "欧元": "EUR", "英镑": "GBP", "日元": "JPY", "€": "EUR", "£": "GBP"}
_UNIT = r"USD|CNY|RMB|EUR|GBP|JPY|人民币|美元|美金|欧元|英镑|日元|€|£"


def _money(text):
    number = r"(?P<number>(?:\d{1,3}(?:,\d{3})+|\d{1,14})(?:\.\d{1,2})?)(?![\d.,])"
    label = r"(?:交易|付款|收款|实收|到账|转账|小写)?金额|(?:transaction )?amount|received"
    match = re.search(
        rf"(?im)^(?:(?:{label})\s*[:：]?\s*(?:[（(](?:小写|元|{_UNIT})[）)])?|[（(]小写[）)])"
        rf"\s*[:：]?\s*(?P<unit>{_UNIT}|[¥￥$])?\s*{number}", text,
    )
    if not match:
        match = re.search(rf"(?im)^(?P<unit>{_UNIT}|[¥￥$])[ \t]*{number}", text)
    amount = Decimal(match["number"].replace(",", "")) if match else None
    explicit = re.search(rf"(?i)(?:币种|币别|currency)\s*[:：]?\s*({_UNIT})", text)
    unit = match["unit"] if match else None
    if explicit:
        unit = explicit[1]
    if not unit or unit in "¥￥$":
        other = re.search(rf"(?i)(?<![a-z])({_UNIT})(?![a-z])", text)
        if other:
            unit = other[1]
        elif unit != "$" and re.search(r"人民币|[零壹贰叁肆伍陆柒捌玖拾佰仟万亿\d]元|银行回单|电子回单|收款回单|交易凭证", text):
            unit = "CNY"
        else:
            unit = ""
    unit = unit.upper()
    return format(amount, "f") if amount and amount > 0 else "", _CURRENCIES.get(unit, unit)


def _transaction_date(text):
    stamp = (r"(?<!\d)(20\d{2})(?:[年./-](\d{1,2})[月./-](\d{1,2})日?|(\d{2})(\d{2}))"
             r"(?:\s*((?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?))?(?!\d)")
    match = re.search(r"(?:交易|付款|转账|入账|支付)(?:日期|时间)\s*[:：]?\s*" + stamp, text)
    if not match:
        match = re.search(r"(?im)^(?:(?:日期|(?:payment |transaction )?date)\s*[:：]?\s*)?" + stamp, text)
    if not match:
        return "", ""
    try:
        day = date(int(match[1]), int(match[2] or match[4]), int(match[3] or match[5]))
    except ValueError as error:
        raise ReceiptAnalysisError("Receipt date is invalid") from error
    return day.isoformat(), match[6] or ""


def _is_payment_details(text):
    return "Payment Transaction Details" in text and "Debtor Details" in text


def _payment_details_pdf(content):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(BytesIO(content))
        layout = reader.pages[0].extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
        if len(reader.pages) > 1:
            layout += "\n" + reader.pages[1].extract_text()
        return layout
    except (PdfReadError, OSError, ValueError) as error:
        raise ReceiptAnalysisError("Unable to read payment details") from error


def _payment_details(text):
    # The debit account holds the full name; the Company Name cell can be truncated.
    debtor = text.partition("Debtor Details")[2].partition("Payment Details")[0]
    beneficiary = text.partition("Beneficiary Details")[2].partition("Beneficiary Address Details")[0]
    result = {"payer": "", "payee": "", "receipt_date": "", "currency": "", "amount": ""}
    account = re.search(
        r"^\s*(?:([^\n]+)\n[ \t]*)?Debit Account[ \t]+(.+?)(?=[ \t]+-[ \t]+[\d*]|  +Company Name|$)",
        debtor, re.M,
    )
    # Plain PDF extraction can place the values before their labels.
    if not account or "Company Name" in account[2]:
        account = re.search(r"^\s*([^\n]+(?:\n[^\n]+)?) +-[ \t]+[\d*]", debtor)
    if account:
        result["payer"] = _clean(" ".join(account.groups("")))
    name = re.search(
        r"(?m)^[ \t]*Name[ \t]+(?!Beneficiary Country)(.+?)(?:  +Beneficiary Country/Market.*)?$"
        r"(?:\n[ \t]{2,}(?!Inquired Beneficiary)(\S[^\n]*))?", beneficiary,
    )
    if not name:
        name = re.search(r"(?m)^Name Beneficiary Country/Market.*\n[^\n]+\n"
                         r"([^\n]+(?:\n[^\n]+)*)\nInquired Beneficiary Name", beneficiary)
    if name:
        result["payee"] = _clean(" ".join(name.groups("")))
    local_name = re.search(r"Beneficiary Name in Local[ \t]+([^\n]+)", text)
    if not result["payee"] and local_name and local_name[1].strip() != "-":
        result["payee"] = _clean(local_name[1])

    number = r"([A-Z]{3})\s+([\d,]+(?:\.\d{1,2})?)(?![\d.])"
    debit = re.search(r"Debit Amount\s+" + number, text) or re.search(number + r"\s*Debit Amount", text)
    if debit:
        result["amount"], result["currency"] = _money(f"Amount: {debit[1]} {debit[2]}")
    for label, key in (("Debit Date", "receipt_date"), ("Value Date", "value_date")):
        day = r"(\d{2}/\d{2}/20\d{2})"
        match = re.search(label + r"\s+" + day, text) or re.search(day + r"\s*" + label, text)
        if match:
            try:
                result[key] = datetime.strptime(match[1], "%d/%m/%Y").date().isoformat()
            except ValueError as error:
                raise ReceiptAnalysisError(f"Invalid {label}") from error
    status = re.search(r"(?m)^[ \t]*Status[ \t]+(.+)", text)
    if status:
        result["payment_status"] = _clean(status[1])
    # Release to the bank is not confirmation of settlement.
    released = re.search(r"RELEASED TO BANK[^\n]*?(\d{2}/\d{2}/20\d{2}\s+\d{1,2}:\d{2}:\d{2} [AP]M [A-Z]+)", text)
    if released:
        result["released_to_bank_raw"] = _clean(released[1])
    return result


def parse_receipt_text(text):
    if _is_payment_details(text or ""):
        return _payment_details(text)
    normalized = "\n".join(line.strip() for line in str(text or "").splitlines() if line.strip())
    normalized = normalized.replace("：", ":").replace("\u3000", " ")
    # Searchable PDFs can put several labeled cells on one line.
    normalized = re.sub(
        r"(?i)[ \t;；]+(?=(?:[收付]款[人方]|开户行|账号|(?:交易|付款|收款|转账)?金额|"
        r"payer|payee|(?:transaction )?amount|currency)\s*:)", "\n", normalized,
    )
    amount, currency = _money(normalized)
    receipt_date, receipt_time = _transaction_date(normalized)

    payer = _labeled(normalized, (
        "付款人", "付款方", "付款人户名", "付款人名称", "付款账户名称",
        "汇款人", "汇款方", "汇款人名称", "付款账户开户名",
        "payer", "payer name", "sender", "remitter",
    ))
    payee = _labeled(normalized, (
        "收款人", "收款方", "收款人户名", "收款人名称", "收款账户名称",
        "收款单位", "收款账户开户名", "对方户名",
        "payee", "payee name", "recipient", "beneficiary",
    ))
    return {
        "receipt_date": receipt_date,
        **({"receipt_time": receipt_time} if receipt_time else {}),
        "amount": amount,
        "currency": currency,
        "payer": payer,
        "payee": payee,
    }


def analyze_receipt(filename, content):
    extension = Path(filename).suffix.lower()
    text = ""
    fields = []
    if extension == ".pdf":
        from docs_analysis.pdf_analysis import PdfAnalysisError, extract_pdf_text

        try:
            _page_count, text = extract_pdf_text(content)
            if _is_payment_details(text):
                text = _payment_details_pdf(content)
        except PdfAnalysisError:
            text = ""
    elif extension not in {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}:
        raise ReceiptAnalysisError("Unsupported receipt file type")
    if not text.strip():
        from docs_analysis.image_analysis import extract_receipt_ocr_data

        try:
            data = extract_receipt_ocr_data(content, extension)
            text = data["text"]
            for page in data.get("pages", []):
                fields.extend(_table_fields(page["items"]))
        except (OSError, RuntimeError, ValueError) as error:
            raise ReceiptAnalysisError("Receipt OCR failed") from error
    if not text.strip():
        raise ReceiptAnalysisError("Receipt OCR returned no text")
    result = parse_receipt_text("\n".join([*fields, text]))
    result["recognized_text"] = text
    return result
