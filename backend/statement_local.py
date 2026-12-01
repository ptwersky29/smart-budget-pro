"""Conservative local parsing of explicit bank export formats.

Never infer payment direction from a category. Unsupported/ambiguous layouts
must go through the reviewed extraction path instead of silently losing rows.
"""
import csv
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation


def _header(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _date(value: str) -> str:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("Unsupported date format")


def _money(value: str) -> Decimal:
    raw = value.strip().replace(",", "").replace("£", "").replace(" ", "")
    if not raw:
        return Decimal(0)
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    if not re.fullmatch(r"[+-]?\d+(?:\.\d{1,2})?", raw):
        raise ValueError("Invalid amount")
    amount = Decimal(raw)
    if not amount.is_finite():
        raise ValueError("Non-finite amount")
    return amount


def _row(date, description, amount):
    if not description.strip() or not amount:
        raise ValueError("Missing transaction description or amount")
    return {
        "date": _date(date), "description": description.strip(),
        "merchant": None, "amount": float(amount),
        "category": "uncategorized", "is_income": amount > 0, "confidence": 1.0,
    }


def parse_csv_locally(content: bytes) -> dict | None:
    try:
        source = content.decode("utf-8-sig")
        dialect = csv.Sniffer().sniff(source[:4096], delimiters=",;\t")
        reader = csv.DictReader(io.StringIO(source), dialect=dialect)
        headers = {_header(h): h for h in reader.fieldnames or []}
        def find(*names):
            return next((headers[n] for n in names if n in headers), None)
        date = find("date", "transactiondate", "bookingdate", "completeddate")
        description = find("description", "transactiondescription", "details", "payee", "merchant", "name", "narrative")
        amount = find("amount", "transactionamount", "amountgbp")
        debit = find("debit", "debitamount", "moneyout", "paidout", "withdrawals")
        credit = find("credit", "creditamount", "moneyin", "paidin", "deposits")
        currency = find("currency", "transactioncurrency")
        if not date or not description or not (amount or (debit and credit)):
            return None
        transactions = []
        currencies = set()
        for row in reader:
            if not any(str(v or "").strip() for v in row.values()):
                continue
            if None in row or any(v is None for v in row.values()):
                return None
            if currency:
                currencies.add((row[currency] or "").strip().upper())
            if debit and credit:
                outgoing, incoming = _money(row[debit]), _money(row[credit])
                if outgoing and incoming:
                    return None
                value = abs(incoming) - abs(outgoing)
            elif amount:
                value = _money(row[amount])
            else:
                return None
            transactions.append(_row(row[date], row[description], value))
        if len(currencies) > 1 or (currencies and not currencies <= {"GBP", "USD", "EUR"}):
            return None
        return {"currency": next(iter(currencies), "GBP"), "transactions": transactions} if transactions else None
    except (UnicodeError, csv.Error, ValueError, InvalidOperation, KeyError, TypeError):
        return None


# Supported PDF text layouts contain complete date, description and explicit
# signed amount or CR/DR marker on each row. Running balances are optional.
_PDF_ROW = re.compile(
    r"^\s*(\d{1,2}[/-]\d{1,2}[/-]\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
    r"\s+(.+?)\s+([+-]?\s*£?\s*\d[\d,]*\.\d{2})\s*(CR|DR)?"
    r"(?:\s+£?\s*-?\d[\d,]*\.\d{2})?\s*$", re.IGNORECASE,
)
_DATE_PREFIX = re.compile(r"^\s*(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4})")


def parse_pdf_locally(text: str) -> dict | None:
    transactions = []
    in_table = False
    ended = False
    try:
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            lowered = line.lower()
            if ("date" in lowered and ("description" in lowered or "details" in lowered)
                    and "amount" in lowered and ("signed" in lowered or "cr/dr" in lowered)):
                in_table = True
                ended = False
                continue
            if not in_table or ended:
                continue
            if re.match(r"^(?:closing balance|total transactions|end of statement)\b", lowered):
                ended = True
                continue
            match = _PDF_ROW.fullmatch(line)
            if not match:
                # Refuse unknown rows (including wrapped descriptions) rather than
                # silently claiming a partial statement was imported.
                return None
            when, description, raw_amount, direction = match.groups()
            raw_amount = raw_amount.replace(" ", "")
            if not direction and not raw_amount.startswith(("+", "-")):
                return None
            amount = _money(raw_amount)
            if direction:
                amount = abs(amount) * (-1 if direction.upper() == "DR" else 1)
            transactions.append(_row(when, description, amount))
        if not in_table or not ended or not transactions:
            return None
        # Restrict local parsing to GBP layouts; other formats use AI.
        if re.search(r"\b(?:USD|EUR)\b|[$€]", text):
            return None
        return {"currency": "GBP", "transactions": transactions}
    except (ValueError, InvalidOperation):
        return None
