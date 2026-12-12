from datetime import date
from decimal import Decimal, InvalidOperation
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
    match = re.search(rf"(?im)(?:{pattern})\s*[:：]?\s*([^\r\n;；]+)", text)
    if match:
        return _clean(match.group(1))
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    for index, line in enumerate(lines[:-1]):
        if re.fullmatch(rf"(?i)(?:{pattern})\s*[:：]?", line):
            return _clean(lines[index + 1])
    return ""


def parse_receipt_text(text):
    normalized = str(text or "").replace("\u3000", " ")
    currency_match = re.search(r"(?i)\b(USD|CNY|RMB|EUR|GBP|JPY)\b", normalized)
    if currency_match:
        currency = currency_match.group(1).upper()
        if currency == "RMB":
            currency = "CNY"
    elif re.search(r"人民币|元\b", normalized):
        currency = "CNY"
    elif re.search(r"美元|美金", normalized):
        currency = "USD"
    else:
        currency = "CNY" if re.search(r"银行回单|电子回单|收款回单|交易凭证", normalized) else ""

    amount_match = None
    amount_labels = (
        r"交易金额|付款金额|收款金额|实收金额|到账金额|转账金额|金额"
        r"|amount|transaction amount|received"
    )
    for pattern in (
        rf"(?i)(?:{amount_labels})\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]?\s*(?:RMB|CNY|USD|EUR|GBP|JPY|人民币|美元|\$|¥|￥)?\s*([0-9][0-9,]*(?:\.\d{{1,2}})?)",
        r"(?i)(?:RMB|CNY|USD|EUR|GBP|JPY|人民币|美元|\$|¥|￥)\s*([0-9][0-9,]*(?:\.\d{1,2})?)",
    ):
        amount_match = re.search(pattern, normalized)
        if amount_match:
            break
    amount = None
    if amount_match:
        amount_text = amount_match.group(1).replace(",", "")
        try:
            amount = Decimal(amount_text)
        except InvalidOperation:
            amount = None
        if amount is not None and amount <= 0:
            amount = None

    date_match = re.search(
        r"(?<!\d)(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})(?:日)?(?!\d)",
        normalized,
    )
    compact_date = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", normalized)
    date_match = date_match or compact_date
    if date_match:
        try:
            receipt_date = date(
                int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
            ).isoformat()
        except ValueError as error:
            raise ReceiptAnalysisError("Receipt date is invalid") from error
    else:
        receipt_date = ""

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
        "amount": format(amount, "f") if amount is not None else "",
        "currency": currency,
        "payer": payer,
        "payee": payee,
    }


def analyze_receipt(filename, content):
    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        from docs_analysis.pdf_analysis import PdfAnalysisError, extract_pdf_text
        from docs_analysis.image_analysis import extract_document_ocr_text

        try:
            _page_count, text = extract_pdf_text(content)
        except PdfAnalysisError:
            text = ""
        if not text.strip():
            try:
                text = extract_document_ocr_text(content, extension)
            except (OSError, RuntimeError, ValueError) as error:
                raise ReceiptAnalysisError("Receipt OCR failed") from error
    elif extension in {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}:
        from docs_analysis.image_analysis import extract_document_ocr_text

        try:
            text = extract_document_ocr_text(content, extension)
        except (OSError, RuntimeError, ValueError) as error:
            raise ReceiptAnalysisError("Receipt OCR failed") from error
    else:
        raise ReceiptAnalysisError("Unsupported receipt file type")
    if not text.strip():
        text = "Unable to extract receipt text"
    result = parse_receipt_text(text)
    result["recognized_text"] = text
    return result
