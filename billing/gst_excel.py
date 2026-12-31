"""Excel files for GSTR-1 and the GSTR-3B working sheet. Needs:  pip install openpyxl"""
import io

from .gstr_calc import TAX, gstr1_totals
from .helpers import STATES

_NAMES = dict(STATES)


def pos_label(code: str) -> str:
    return f"{code}-{_NAMES.get(code, '')}"


def _workbook():
    from openpyxl import Workbook
    return Workbook()


def _sheet(wb, name, headers, rows, money_cols=()):
    from openpyxl.styles import Font
    ws = wb.create_sheet(name)
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(r)
    for i, h in enumerate(headers, 1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows if i - 1 < len(r)] or [10])
        ws.column_dimensions[ws.cell(1, i).column_letter].width = min(width + 2, 40)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            if hasattr(c.value, "year"):
                c.number_format = "dd-mmm-yy"
    ws.freeze_panes = "A2"
    return ws


def _to_bytes(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def gstr1_workbook(data, company_name, gstin, label) -> bytes:
    wb = _workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append([f"GSTR-1 data  -  {company_name}"])
    ws.append(["GSTIN", gstin])
    ws.append(["Return period", label])
    ws.append([])
    ws.append(["Table", "Rows", "Taxable value", "IGST", "CGST", "SGST"])
    for key, title in (("b2b", "4  B2B invoices"), ("b2cl", "5  B2C large invoices"), ("b2cs", "7  B2C small (consolidated, net of returns)"),
                       ("cdnr", "9B Credit notes - registered"), ("cdnur", "9B Credit notes - unregistered")):
        ws.append([title, len(data[key])] + [sum((r[k] for r in data[key]), 0) for k in TAX])
    t = gstr1_totals(data)
    ws.append(["Net outward (credit notes subtracted)", ""] + [t[k] for k in TAX])
    ws.append([])
    ws.append(["Notes"])
    ws.append(["Layout follows the GST offline tool's columns. If GSTN changes a template, paste the columns across."])
    ws.append(["Credit notes to unregistered buyers are netted off table 7 unless the original would be a large invoice."])
    for w in data["warnings"]:
        ws.append(["CHECK: " + w])
    ws.column_dimensions["A"].width = 52

    base = ["Rate", "Taxable Value", "Cess Amount", "IGST (ref)", "CGST (ref)", "SGST (ref)"]
    _sheet(wb, "b2b", ["GSTIN/UIN of Recipient", "Receiver Name", "Invoice Number", "Invoice date", "Invoice Value",
                       "Place Of Supply", "Reverse Charge", "Invoice Type"] + base,
           [[r["gstin"], r["name"], r["number"], r["date"], r["value"], pos_label(r["pos"]), r["rchrg"], "Regular",
             r["rate"], r["taxable"], 0, r["igst"], r["cgst"], r["sgst"]] for r in data["b2b"]])
    _sheet(wb, "b2cl", ["Invoice Number", "Invoice date", "Invoice Value", "Place Of Supply", "Rate", "Taxable Value",
                        "Cess Amount", "IGST (ref)"],
           [[r["number"], r["date"], r["value"], pos_label(r["pos"]), r["rate"], r["taxable"], 0, r["igst"]]
            for r in data["b2cl"]])
    _sheet(wb, "b2cs", ["Type", "Place Of Supply", "Rate", "Taxable Value", "Cess Amount", "IGST (ref)", "CGST (ref)", "SGST (ref)"],
           [["OE", pos_label(r["pos"]), r["rate"], r["taxable"], 0, r["igst"], r["cgst"], r["sgst"]] for r in data["b2cs"]])
    _sheet(wb, "cdnr", ["GSTIN/UIN of Recipient", "Receiver Name", "Note Number", "Note Date", "Note Type", "Place Of Supply",
                        "Reverse Charge", "Note Supply Type", "Note Value"] + base,
           [[r["gstin"], r["name"], r["number"], r["date"], "C", pos_label(r["pos"]), r["rchrg"], "Regular", r["value"],
             r["rate"], r["taxable"], 0, r["igst"], r["cgst"], r["sgst"]] for r in data["cdnr"]])
    _sheet(wb, "cdnur", ["UR Type", "Note Number", "Note Date", "Note Type", "Place Of Supply", "Note Value", "Rate",
                         "Taxable Value", "Cess Amount", "IGST (ref)"],
           [["B2CL", r["number"], r["date"], "C", pos_label(r["pos"]), r["value"], r["rate"], r["taxable"], 0, r["igst"]]
            for r in data["cdnur"]])
    _sheet(wb, "exemp", ["Description", "Nil Rated Supplies", "Exempted (other than nil rated/non GST supply)", "Non-GST supplies"],
           [[r["nature"], r["nil"], 0, 0] for r in data["nil"]])
    hsn_head = ["HSN", "Description", "UQC", "Total Quantity", "Total Value", "Rate", "Taxable Value",
                "Integrated Tax Amount", "Central Tax Amount", "State/UT Tax Amount", "Cess Amount"]
    hsn_row = lambda r: [r["hsn"], r["desc"], r["uqc"], r["qty"], r["value"], r["rate"], r["taxable"],
                         r["igst"], r["cgst"], r["sgst"], 0]
    _sheet(wb, "hsn(b2b)", hsn_head, [hsn_row(r) for r in data["hsn_b2b"]])
    _sheet(wb, "hsn(b2c)", hsn_head, [hsn_row(r) for r in data["hsn_b2c"]])
    _sheet(wb, "docs", ["Nature of Document", "Sr. No. From", "Sr. No. To", "Total Number", "Cancelled"],
           [[r["nature"], r["from"], r["to"], r["total"], r["cancelled"]] for r in data["docs"]])
    return _to_bytes(wb)


def gstr3b_workbook(t, company_name, gstin, label) -> bytes:
    wb = _workbook()
    ws = wb.active
    ws.title = "GSTR-3B"
    A = ws.append
    A([f"GSTR-3B working sheet  -  {company_name}"])
    A(["GSTIN", gstin])
    A(["Return period", label])
    A(["This is a working sheet to check against the portal. Outward figures on the portal come from your GSTR-1."])
    A([])
    A(["3.1 Outward supplies", "Taxable value", "IGST", "CGST", "SGST", "Cess"])
    A(["(a) Taxable, other than zero rated / nil / exempt", t["t31a"]["taxable"], t["t31a"]["igst"], t["t31a"]["cgst"], t["t31a"]["sgst"], 0])
    A(["(c) Other outward (nil rated, exempted)", t["t31c"], 0, 0, 0, 0])
    A([])
    A(["3.2 Inter-state to unregistered persons", "Place of supply", "Taxable value", "IGST"])
    for r in t["t32"]:
        A(["", pos_label(r["pos"]), r["taxable"], r["igst"]])
    A([])
    A(["4(A)(5) All other ITC (from your purchase bills)", "", "IGST", "CGST", "SGST", "Cess"])
    A(["Eligible ITC per books", "", t["t4a5"]["igst"], t["t4a5"]["cgst"], t["t4a5"]["sgst"], 0])
    A(["Compare with GSTR-2B before claiming; claim only what the portal shows."])
    A([])
    A(["5 Inward nil-rated / exempt", "Inter-state", "Intra-state"])
    A(["", t["t5"]["inter"], t["t5"]["intra"]])
    A([])
    A(["6.1 Estimated payment", "IGST", "CGST", "SGST"])
    A(["Tax payable", t["liability"]["igst"], t["liability"]["cgst"], t["liability"]["sgst"]])
    for credit in ("igst", "cgst", "sgst"):
        u = t["itc_used"][credit]
        A([f"  paid using {credit.upper()} credit", u["igst"], u["cgst"], u["sgst"]])
    A(["Cash to pay", t["cash"]["igst"], t["cash"]["cgst"], t["cash"]["sgst"]])
    A(["Credit carried forward", t["carry"]["igst"], t["carry"]["cgst"], t["carry"]["sgst"]])
    A(["Does not include credit brought forward, reverse-charge purchases, interest or late fee."])
    ws.column_dimensions["A"].width = 58
    for col in "BCDEF":
        ws.column_dimensions[col].width = 18
    return _to_bytes(wb)
