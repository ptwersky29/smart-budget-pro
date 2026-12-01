"""On-demand Penni period reports. No scheduled work or data mutations."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Callable, Literal, cast
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.graphics.shapes import Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Table, TableStyle
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from auth import get_current_user
from db import BankAccount, Budget, Category, SplitTransaction, Transaction

router = APIRouter()
ACCENT = "#5B5CF0"
INK = "#17172C"
MUTED = "#66677B"
PALE = "#F4F4FA"
ZERO = Decimal("0.00")
ONE_DAY = timedelta(days=1)


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def next_month(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def previous_range(start: date, end: date, period: str) -> tuple[date, date]:
    """End dates are exclusive. Month-to-date compares equal elapsed days."""
    if period in ("this-week", "last-week"):
        return start - timedelta(days=7), end - timedelta(days=7)
    if period in ("this-month", "last-month") and start.day == 1:
        previous = (start - ONE_DAY).replace(day=1)
        return previous, start if end == next_month(start) else min(start, previous + (end - start))
    return start - (end - start), start


def utc(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)


def day_of(value: datetime) -> date:
    # Match the UTC day boundaries already used by Penni's dashboard.
    return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()


def included(tx) -> bool:
    return (tx.approval_status == "approved"
            and tx.tx_type != "transfer" and not tx.transfer_pair_id)


def effective_lines(txs, split_map):
    """A split replaces its parent in summaries, as in the finance engine."""
    result = []
    for tx in txs:
        if not included(tx):
            continue
        splits = split_map.get(tx.transaction_id, [])
        base = (day_of(tx.date), tx.currency or "GBP")
        if splits:
            for split in splits:
                result.append((*base, split.category or tx.category or "uncategorized",
                               "", abs(money(split.amount)) * (1 if tx.amount >= 0 else -1)))
        else:
            result.append((*base, tx.category or "uncategorized", tx.subcategory or "", money(tx.amount)))
    return result


def totals(lines, start, end):
    values = defaultdict(lambda: [ZERO, ZERO])
    for day, currency, _category, _sub, amount in lines:
        if start <= day < end:
            values[currency][0 if amount >= 0 else 1] += abs(amount)
    return values


def category_rows(lines, start, end, labels, subcategories=False):
    values = defaultdict(lambda: [ZERO, ZERO])
    for day, currency, category, sub, amount in lines:
        if start <= day < end:
            name = labels.get(category, category.replace("_", " ").title())
            key = (currency, name, sub or "Unspecified") if subcategories else (currency, name)
            values[key][0 if amount >= 0 else 1] += abs(amount)
    return [list(key) + amounts for key, amounts in sorted(values.items(), key=lambda item: (item[0][0], -item[1][1], item[0][1:]))]


async def gather(session, uid: str, start: date, end: date, period: str):
    prev_start, prev_end = previous_range(start, end, period)
    # Fetch once, including earlier month days needed for monthly budget context.
    floor = min(start.replace(day=1), prev_start)
    txs = (await session.execute(select(Transaction).where(
        Transaction.user_id == uid, Transaction.date >= utc(floor),
        Transaction.date < utc(end)).order_by(Transaction.date.desc(), Transaction.id.desc()))).scalars().all()
    split_map = defaultdict(list)
    # Batch IDs to avoid database bind-parameter limits.
    ids = [tx.transaction_id for tx in txs]
    for i in range(0, len(ids), 1000):
        splits = (await session.execute(select(SplitTransaction).where(
            SplitTransaction.user_id == uid,
            SplitTransaction.parent_transaction_id.in_(ids[i:i + 1000])))).scalars().all()
        for split in splits:
            split_map[split.parent_transaction_id].append(split)
    lines = effective_lines(txs, split_map)
    current = totals(lines, start, end)
    previous = totals(lines, prev_start, prev_end)
    categories = (await session.execute(select(Category).where(Category.user_id == uid))).scalars().all()
    labels = {c.name: c.label or c.name.replace("_", " ").title() for c in categories}

    def label(category):
        return labels.get(category, (category or "uncategorized").replace("_", " ").title())

    accounts = (await session.execute(select(BankAccount).where(
        BankAccount.user_id == uid).order_by(BankAccount.sort_order, BankAccount.name))).scalars().all()
    account_names = {a.account_id: a.name for a in accounts}
    selected = [tx for tx in txs if start <= day_of(tx.date) < end]
    rows = []
    movements = defaultdict(lambda: ZERO)
    for tx in selected:
        status = ("Transfer" if tx.tx_type == "transfer" or tx.transfer_pair_id
                  else "Included" if included(tx) else tx.approval_status or "Unapproved")
        if tx.pending:
            status += " / pending"
        splits = split_map.get(tx.transaction_id, [])
        category = ", ".join(dict.fromkeys(label(s.category or tx.category) for s in splits)) if splits else label(tx.category)
        rows.append([day_of(tx.date).isoformat(), tx.description or tx.merchant_name or "",
                     account_names.get(tx.account_id, "Unknown account"), category,
                     tx.subcategory or "", tx.currency or "GBP", money(tx.amount), status])
        if tx.approval_status == "approved":
            movements[(tx.account_id, tx.currency or "GBP")] += money(tx.amount)

    months = []
    cursor = start.replace(day=1)
    while cursor < end:
        months.append(cursor)
        cursor = next_month(cursor)
    budgets = (await session.execute(select(Budget).where(
        Budget.user_id == uid, Budget.month.in_([m.strftime("%Y-%m") for m in months]),
        Budget.budget_type == "everyday").order_by(Budget.month, Budget.category))).scalars().all()
    event_budgets = (await session.execute(select(Budget).where(
        Budget.user_id == uid, Budget.budget_type == "event",
        Budget.event_date >= utc(start), Budget.event_date < utc(end))
        .order_by(Budget.event_date, Budget.category))).scalars().all()

    # Use the full monthly limit with actual month-to-date spend, not a fictitious
    # weekly limit. Separate selected-range spend for weekly/custom reports.
    monthly_spend = defaultdict(lambda: ZERO)
    selected_spend = defaultdict(lambda: ZERO)
    for day, currency, category, _sub, amount in lines:
        if currency != "GBP" or amount >= 0 or day >= end:
            continue
        month = day.strftime("%Y-%m")
        monthly_spend[(month, category)] += -amount
        if start <= day:
            selected_spend[(month, category)] += -amount
    budget_rows = []
    for b in budgets:
        spent = monthly_spend[(b.month, b.category)]
        budget_rows.append([b.month, label(b.category), money(b.amount),
                            selected_spend[(b.month, b.category)], spent, money(b.amount) - spent])
    event_rows = [[day_of(b.event_date).isoformat() if b.event_date else "",
                   b.event_group_name or "Event", label(b.category), money(b.amount)]
                  for b in event_budgets]
    account_rows = [[a.name, a.currency or "GBP", money(a.balance) if a.balance is not None else None,
                     movements[(a.account_id, a.currency or "GBP")],
                     a.balance_updated_at.isoformat()[:10] if a.balance_updated_at else ""]
                    for a in accounts]
    overview = []
    comparison = []
    for currency in sorted(set(current) | set(previous) | {"GBP"}):
        income, spend = current[currency]
        prev_income, prev_spend = previous[currency]
        overview.append([currency, income, spend, income - spend])
        comparison.append([currency, prev_income, prev_spend, prev_income - prev_spend,
                           income - prev_income, spend - prev_spend])
    notes = [
        "Totals use approved transactions; transfers are excluded from income and spending but appear below.",
        "Split allocations replace the parent in category totals; the transaction list shows each original entry once.",
        "Amounts are grouped by currency; no exchange rates are assumed. Budgets follow Penni's GBP budget convention.",
        "Monthly budget limits are stored limits, compared with recorded spending through the report end date.",
        "Event budget allocations are shown separately; category spending cannot reliably be attributed to individual events.",
        "Account balances are latest stored values, not historical closing balances. Movement includes approved transfers.",
        f"Previous comparison: {prev_start.isoformat()} to {(prev_end - ONE_DAY).isoformat()}.",
    ]
    return {
        "notes": notes,
        "sections": [
            ("Overview", ["Currency", "Income", "Spending", "Net cash flow"], overview),
            ("Categories", ["Currency", "Category", "Income", "Spending"], category_rows(lines, start, end, labels)),
            ("Subcategories", ["Currency", "Category", "Subcategory", "Income", "Spending"],
             category_rows(lines, start, end, labels, True)),
            ("Budgets", ["Month", "Category", "Limit (GBP)", "Range spend", "Month spend", "Remaining"], budget_rows),
            ("Event budgets", ["Date", "Event", "Category", "Limit (GBP)"], event_rows),
            ("Accounts", ["Account", "Currency", "Latest balance", "Range movement", "Balance date"], account_rows),
            ("Comparison", ["Currency", "Prev. income", "Prev. spend", "Prev. net", "Income change", "Spend change"], comparison),
            ("Transactions", ["Date", "Description", "Account", "Category", "Subcategory", "Currency", "Amount", "Status"], rows),
        ],
    }


def as_text(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return f"{value:,.2f}"
    return str(value)


def pdf_bytes(data, title: str) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=25 * mm, bottomMargin=17 * mm, title=title, author="Penni")
    heading = ParagraphStyle("heading", fontName="Helvetica-Bold", fontSize=19,
                             leading=23, textColor=colors.HexColor(INK), spaceAfter=9)
    section = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=12,
                             leading=15, spaceBefore=12, spaceAfter=6,
                             textColor=colors.HexColor(INK), keepWithNext=True)
    body = ParagraphStyle("body", fontName="Helvetica", fontSize=8, leading=11,
                          textColor=colors.HexColor(INK))
    small = ParagraphStyle("small", parent=body, fontSize=7, leading=9,
                           textColor=colors.HexColor(MUTED), spaceAfter=3)
    th = ParagraphStyle("th", parent=body, fontName="Helvetica-Bold", fontSize=7, leading=9)
    right = ParagraphStyle("right", parent=body, alignment=2)
    story: list[Flowable] = [Paragraph(escape(title), heading)]
    widths = {
        "Overview": [30, 51, 51, 50],
        "Categories": [22, 80, 40, 40],
        "Subcategories": [19, 50, 53, 30, 30],
        "Budgets": [22, 48, 28, 28, 28, 28],
        "Event budgets": [28, 64, 57, 33],
        "Accounts": [57, 22, 36, 36, 31],
        "Comparison": [22, 32, 32, 32, 32, 32],
        "Transactions": [21, 36, 24, 25, 19, 15, 22, 16],
    }
    for name, headers, rows in data["sections"]:
        if name == "Transactions":
            story.append(Paragraph("Report notes", section))
            story.extend(Paragraph(escape(note), small) for note in data["notes"])
        story.append(Paragraph(name, section))
        if not rows:
            story.append(Paragraph("No records for this period.", small))
            continue
        table_rows = [[Paragraph(escape(h), th) for h in headers]]
        table_rows += [[Paragraph(escape(as_text(v)).replace("\n", "<br/>"), right if isinstance(v, Decimal) else body)
                        for v in row] for row in rows]
        factor = 178 / sum(widths[name])
        table = Table(table_rows, colWidths=[w * mm * factor for w in widths[name]], repeatRows=1, splitByRow=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(PALE)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#E5E5EF")),
        ]))
        story.append(table)
        if name == "Overview":
            gbp = next((row for row in rows if row[0] == "GBP"), None)
            if gbp and max(gbp[1], gbp[2]) > 0:
                chart = Drawing(480, 58)
                # ReportLab's Rect keyword argument annotations are inaccurate.
                rect = cast(Callable[..., Rect], Rect)
                maximum = max(gbp[1], gbp[2])
                for i, (label, value, color) in enumerate([
                    ("Income", gbp[1], "#198565"), ("Spending", gbp[2], ACCENT)
                ]):
                    y = 34 - 23 * i
                    chart.add(String(0, y + 3, label, fontSize=9, fillColor=colors.HexColor(MUTED)))
                    chart.add(rect(75, y, 290, 11, fillColor=colors.HexColor(PALE), strokeColor=None))
                    chart.add(rect(75, y, float(value / maximum) * 290, 11, fillColor=colors.HexColor(color), strokeColor=None))
                    chart.add(String(475, y + 3, f"GBP {value:,.2f}", textAnchor="end", fontSize=9, fillColor=colors.HexColor(INK)))
                story.append(cast(Flowable, chart))

    def frame(canvas, document):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(ACCENT))
        canvas.setFont("Helvetica-Bold", 17)
        logo = Path(__file__).with_name("penni-report-mark.png")
        if logo.is_file():
            canvas.drawImage(str(logo), 14 * mm, A4[1] - 17 * mm, width=10 * mm, height=10 * mm, mask="auto")
        canvas.drawString(27 * mm, A4[1] - 14 * mm, "Penni")
        canvas.setStrokeColor(colors.HexColor("#E5E5EF"))
        canvas.line(14 * mm, A4[1] - 19 * mm, A4[0] - 14 * mm, A4[1] - 19 * mm)
        canvas.setFillColor(colors.HexColor(MUTED))
        canvas.setFont("Helvetica", 8)
        canvas.drawString(14 * mm, 10 * mm, "Penni  |  Financial summary")
        canvas.drawRightString(A4[0] - 14 * mm, 10 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=frame, onLaterPages=frame)
    return buf.getvalue()


def excel_bytes(data, title: str) -> bytes:
    buf = BytesIO()
    workbook = Workbook()
    active = workbook.active
    if active is not None:
        workbook.remove(active)
    for name, headers, rows in data["sections"] + [("Notes", ["Report notes"], [[n] for n in data["notes"]])]:
        sheet = workbook.create_sheet(name)
        sheet.append([title])
        if len(headers) > 1:
            sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
        sheet["A1"].font = Font(bold=True, color=ACCENT[1:], size=15)
        sheet.append(headers)
        for cell in sheet[2]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor=ACCENT[1:])
        for row in rows:
            sheet.append([float(v) if isinstance(v, Decimal) else v for v in row])
            for cell, value in zip(sheet[sheet.max_row], row):
                if isinstance(value, Decimal):
                    cell.number_format = '#,##0.00;[Red](#,##0.00);0.00'
                elif isinstance(value, str):
                    # Descriptions are user/bank-controlled, never Excel formulas.
                    cell.data_type = "s"
        sheet.freeze_panes = "A3"
        if rows:
            sheet.auto_filter.ref = f"A2:{get_column_letter(len(headers))}{sheet.max_row}"
        for col, header in enumerate(headers, 1):
            longest = max([len(header)] + [len(as_text(row[col - 1])) for row in rows])
            sheet.column_dimensions[get_column_letter(col)].width = min(55, max(14, longest + 3))
        sheet["A1"].alignment = Alignment(horizontal="left")
        if name == "Notes":
            sheet.column_dimensions["A"].width = 85
            for row in sheet.iter_rows(min_row=3):
                row[0].alignment = Alignment(wrap_text=True, vertical="top")
                sheet.row_dimensions[row[0].row].height = 32
    workbook.save(buf)
    return buf.getvalue()


@router.get("/period")
async def download_period(
    request: Request,
    date_from: date,
    date_to: date,
    period: Literal["this-week", "last-week", "this-month", "last-month", "custom"] = "custom",
    format: Literal["pdf", "xlsx"] = "pdf",
    user: dict = Depends(get_current_user),
):
    if date_from < date(1900, 1, 1) or date_to < date_from or date_to > datetime.now(timezone.utc).date() + ONE_DAY or (date_to - date_from).days > 366:
        raise HTTPException(400, "Choose a valid report range of up to one year.")
    end = date_to + ONE_DAY
    sm = request.app.state.db
    async with sm() as session:
        data = await gather(session, user["user_id"], date_from, end, period)
    title = f"Financial summary | {date_from:%d %b %Y} - {date_to:%d %b %Y}"
    content = await run_in_threadpool(pdf_bytes if format == "pdf" else excel_bytes, data, title)
    mime = "application/pdf" if format == "pdf" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f'attachment; filename="Penni-{date_from}-to-{date_to}.{format}"',
        "Cache-Control": "private, no-store",
    })
