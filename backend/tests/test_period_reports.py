from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

from openpyxl import load_workbook
from pypdf import PdfReader

from period_reports import effective_lines, excel_bytes, pdf_bytes, previous_range, totals


def test_previous_month_and_week():
    assert previous_range(date(2026, 3, 1), date(2026, 4, 1), "last-month") == (date(2026, 2, 1), date(2026, 3, 1))
    assert previous_range(date(2026, 11, 23), date(2026, 11, 25), "this-week") == (date(2026, 11, 16), date(2026, 11, 18))
    assert previous_range(date(2026, 11, 23), date(2026, 11, 30), "last-week") == (date(2026, 11, 16), date(2026, 11, 23))


def test_totals_exclude_transfers_and_review_and_use_split_once():
    def tx(id, amount, status="approved", kind=None):
        return SimpleNamespace(transaction_id=id, amount=amount, approval_status=status,
                               tx_type=kind, transfer_pair_id=None, currency="GBP",
                               category="other", subcategory=None,
                               date=datetime(2026, 11, 23, tzinfo=timezone.utc))
    lines = effective_lines([tx("a", -100), tx("b", 400), tx("c", -60, kind="transfer"),
                             tx("d", -30, status="pending")],
                            {"a": [SimpleNamespace(amount=40, category="food"),
                                   SimpleNamespace(amount=60, category="bills")]})
    values = totals(lines, date(2026, 11, 23), date(2026, 11, 24))
    assert values["GBP"] == [Decimal("400"), Decimal("100")]
    assert len(lines) == 3


def test_download_formats_include_all_rows_and_no_excel_formulas():
    data = {"notes": ["Transfers excluded from totals."], "sections": [
        ("Overview", ["Currency", "Income", "Spending", "Net"], [["GBP", Decimal("123.45"), Decimal("20"), Decimal("103.45")]]),
        ("Transactions", ["Date", "Description", "Account", "Category", "Subcategory", "Currency", "Amount", "Status"],
         [["2026-11-23", "=1+1" if i == 0 else f"record {i}", "Current", "Food", "", "GBP", Decimal("-2.50"), "Included"] for i in range(125)])]}
    pdf = PdfReader(BytesIO(pdf_bytes(data, "Financial summary")))
    assert "record 124" in "".join(page.extract_text() for page in pdf.pages)
    book = load_workbook(BytesIO(excel_bytes(data, "Financial summary")))
    assert book["Transactions"].max_row == 127
    assert book["Transactions"]["B3"].data_type == "s"
    assert book["Transactions"]["G3"].value == -2.5
