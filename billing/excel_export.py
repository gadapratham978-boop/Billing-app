"""Download any list or report page as an Excel file.

Add ?format=xlsx to the address of the page (the "Download Excel" button does this).  The page is built
exactly as it is on screen -- same filters, same dates -- but with every row (no paging), and its tables
are copied into an .xlsx file.  So every report that shows a table can be downloaded, and a new report
works without any extra code, as long as its URL name is in EXPORTABLE below.
"""
import contextvars
import io
import re
from html.parser import HTMLParser

from django.core.paginator import Paginator
from django.http import HttpResponse

EXPORTING = contextvars.ContextVar("excel_exporting", default=False)

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# URL names whose page can be downloaded
EXPORTABLE = {
    "ledger_list", "ledger_statement", "year_end", "backup_home",
    "party_list", "party_ledger", "invoice_list", "payment_list", "voucher_list", "expense_list",
    "stock_list", "stock_value", "stock_item", "item_list", "order_list", "order_pending", "pdc_list",
    "daybook", "cash_book", "bank_book", "banking_home", "division_list", "document_list", "gst_home",
    "gst_year", "report_sales", "report_obc", "report_profit_item", "report_profit_customer", "report_ageing", "report_hsn", "report_outstanding_division", "report_cashflow", "audit_log", "pricelist_list", "pricelist_edit", "reminder_list", "report_gstr9", "salesman_list", "report_salesman",
    "report_pl", "report_bs", "report_tb", "report_division", "gstr2b_list", "stock_variants",
}


def pager(qs, per_page):
    """Paginator that shows everything on one page while a page is being exported."""
    return Paginator(qs, 10 ** 9 if EXPORTING.get() else per_page)


# ------------------------------------------------------------------ HTML -> rows
_SKIP = {"script", "style", "form", "select", "button", "nav", "noscript", "option", "textarea"}


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []          # ("title", text) / ("table", rows) / ("note", text)
        self.skip = 0
        self.hide = []            # stack of depth markers for no-print elements
        self.depth = 0
        self.table = None         # rows of the table being read
        self.row = None
        self.cell = None
        self.cell_is_head = False
        self.cell_span = 1
        self.text_tag = None
        self.text = []
        self.head_depth = None    # depth of the .inv-head box (report heading) while inside it
        self.head_buf = []

    def _flush_head(self):
        text = re.sub(r"\s+", " ", "".join(self.head_buf)).strip()
        self.head_buf = []
        if text:
            self.blocks.append(("head", text))

    @staticmethod
    def _classes(attrs):
        return (dict(attrs).get("class") or "").split()

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "input", "img", "meta", "link", "hr"):
            if tag == "br" and self.cell is not None:
                self.cell.append(" ")
            return
        self.depth += 1
        classes = self._classes(attrs)
        if tag in _SKIP:
            self.skip += 1
            self.hide.append((self.depth, "skip"))
            return
        if "no-print" in classes and not (self.table is not None and tag in ("td", "th")):
            self.hide.append((self.depth, "hide"))
        if self.skip or any(k == "hide" for _, k in self.hide):
            return
        if "inv-head" in classes and self.table is None:
            self.head_depth = self.depth
            return
        if self.head_depth is not None:
            self._flush_head()
            return
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.cell_is_head = tag == "th"
            self.cell_span = int(dict(attrs).get("colspan") or 1) if str(dict(attrs).get("colspan") or "1").isdigit() else 1
            self.cell_hidden = "no-print" in classes
        elif tag in ("h1", "h2", "h3", "h4", "p", "small", "b", "div", "caption") and self.table is None:
            if self.text_tag is None and tag in ("h1", "h2", "h3", "h4", "p", "caption"):
                self.text_tag = tag
                self.text = []
        if self.text_tag is not None and self.cell is None:
            pass

    def handle_endtag(self, tag):
        if tag in ("br", "input", "img", "meta", "link", "hr"):
            return
        hidden_now = self.skip or any(k == "hide" for _, k in self.hide)
        if self.hide and self.hide[-1][0] == self.depth:
            kind = self.hide.pop()[1]
            if kind == "skip":
                self.skip -= 1
            self.depth -= 1
            return
        if self.head_depth is not None and not hidden_now:
            self._flush_head()
            if self.depth == self.head_depth:
                self.head_depth = None
            self.depth -= 1
            return
        self.depth -= 1
        if hidden_now:
            return
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            self.row.append((text, self.cell_is_head, self.cell_span))
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            if self.row:
                self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            if self.table:
                self.blocks.append(("table", self.table))
            self.table = None
        elif tag == self.text_tag and self.table is None:
            text = re.sub(r"\s+", " ", "".join(self.text)).strip()
            if text:
                self.blocks.append(("title" if tag in ("h1", "h2", "h3", "h4", "caption") else "note", text))
            self.text_tag = None

    def handle_data(self, data):
        if self.skip or any(k == "hide" for _, k in self.hide):
            return
        if self.head_depth is not None:
            self.head_buf.append(data)
        elif self.cell is not None:
            self.cell.append(data)
        elif self.text_tag is not None:
            self.text.append(data)


def parse_html(html):
    start = html.find("<main")
    if start < 0:
        m = re.search(r'class="wrap"|id="content"', html)
        start = m.start() if m else 0
    c = _Collector()
    c.feed(html[start:])
    return c.blocks


_NUM = re.compile(r"^[-+]?\d[\d,]*(\.\d+)?$")


def _value(text):
    """A cell as a number when it looks like one (so Excel can add it up), otherwise as text."""
    t = text.replace("₹", "").replace("Rs.", "").strip()
    if _NUM.match(t):
        try:
            n = float(t.replace(",", ""))
            if not re.match(r"^0\d", t.replace(",", "")) or t.startswith("0."):   # keep codes like 0612 as text
                return n, ("#,##0.00" if "." in t else "#,##0")
        except ValueError:
            pass

    return text, None


def build_workbook(blocks, company_name, title, subtitle):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\\/*?:\[\]]", " ", title)[:31] or "Report"
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="E8EEF7")
    r = 1
    ws.cell(r, 1, company_name).font = Font(bold=True, size=14)
    r += 1
    ws.cell(r, 1, title).font = Font(bold=True, size=12)
    r += 1
    if subtitle:
        ws.cell(r, 1, subtitle)
        r += 1
    r += 1
    widths = {}
    seen_title = False
    for kind, data in blocks:
        if kind == "head":
            if data.strip().lower() in (company_name.strip().lower(), title.strip().lower()):
                continue
            ws.cell(r, 1, data)
            r += 1
        elif kind == "title":
            if not seen_title and data.strip().lower() == title.strip().lower():
                seen_title = True
                continue
            ws.cell(r, 1, data).font = Font(bold=True, size=12)
            r += 1
        elif kind == "note":
            ws.cell(r, 1, data)
            r += 1
        else:
            rows = data
            # drop columns with an empty heading (action links, icons)
            drop = set()
            if rows and all(h for _, h, _ in rows[0]):
                pos = 0
                for text, is_head, span in rows[0]:
                    if is_head and not text and span == 1:
                        drop.add(pos)
                    pos += span
            for row in rows:
                col, pos = 1, 0
                for text, is_head, span in row:
                    if span == 1 and pos in drop:
                        pos += 1
                        continue
                    value, fmt = _value(text)
                    cell = ws.cell(r, col, value)
                    if fmt:
                        cell.number_format = fmt
                        cell.alignment = Alignment(horizontal="right")
                    if is_head:
                        cell.font = bold
                        cell.fill = head_fill
                    elif row is rows[-1] and len(rows) > 2 and re.match(r"(?i)^(grand )?total", row[0][0] or ""):
                        cell.font = bold
                    widths[col] = max(widths.get(col, 8), min(len(text) + 2, 48)) if span == 1 else widths.get(col, 8)
                    col += span
                    pos += span
                r += 1
            r += 1
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w
    ws.sheet_view.showGridLines = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_response(request, response, url_name):
    """Turn the page's HTML response into an Excel download."""
    html = response.content.decode(response.charset or "utf-8", "replace")
    blocks = parse_html(html)
    company = getattr(request, "company", None)
    cname = (company.name if company else "").strip().lower()
    title = next((t for k, t in blocks if k in ("title", "head") and t.strip().lower() != cname),
                 url_name.replace("_", " ").title())
    g = request.GET
    parts = []
    if g.get("from") or g.get("to"):
        parts.append(f"Period: {g.get('from', '')} to {g.get('to', '')}")
    elif g.get("on") or g.get("as_on"):
        parts.append(f"As on: {g.get('on') or g.get('as_on')}")
    if g.get("q"):
        parts.append(f"Search: {g['q']}")
    content = build_workbook(blocks, company.name if company else "", title, "  |  ".join(parts))
    name = re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_") or url_name
    out = HttpResponse(content, content_type=XLSX)
    out["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
    return out
