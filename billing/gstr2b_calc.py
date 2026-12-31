"""
GSTR-2B reconciliation. Pure Python (no Django).

  * parse_json  : the GSTR-2B JSON downloaded from the GST portal
  * parse_sheets: the GSTR-2B Excel downloaded from the portal (given as rows of cells; columns are found by their headings)
  * match       : compare the portal's documents with the purchase bills / expense bills in the books
"""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

ZERO = Decimal("0.00")
TOL = Decimal("1.00")
MATCHED, MISMATCH, PROBABLE, NOT_IN_2B, NOT_IN_BOOKS = "MATCHED", "MISMATCH", "PROBABLE", "NOT_IN_2B", "NOT_IN_BOOKS"
STATUS_LABEL = {MATCHED: "Matched", MISMATCH: "Amounts differ", PROBABLE: "Probable match (number differs)",
                NOT_IN_2B: "In your books, not in 2B", NOT_IN_BOOKS: "In 2B, not in your books"}
ORDER = [MISMATCH, NOT_IN_BOOKS, NOT_IN_2B, PROBABLE, MATCHED]


def _d(x) -> Decimal:
    if x is None or x == "":
        return ZERO
    if isinstance(x, str):
        x = x.replace(",", "").replace("₹", "").strip() or "0"
    return Decimal(str(x)).quantize(Decimal("0.01"))


def parse_date(x):
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    s = str(x or "").strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def norm_number(s) -> str:
    """INV/0045, inv-45 and INV45 all become INV45."""
    s = re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
    return re.sub(r"(?<![0-9])0+(?=[0-9])", "", s)


def _doc(gstin, name, kind, ntty, number, dt, value, taxable, igst, cgst, sgst, cess, itc, reason, pos):
    return {"gstin": (gstin or "").strip().upper(), "name": name or "", "kind": kind, "ntty": ntty,
            "number": str(number or "").strip(), "date": parse_date(dt), "value": _d(value), "taxable": _d(taxable),
            "igst": _d(igst), "cgst": _d(cgst), "sgst": _d(sgst), "cess": _d(cess),
            "itc": "N" if str(itc).strip().upper() in ("N", "NO") else "Y", "reason": reason or "", "pos": pos or ""}


# ------------------------------------------------------------------ JSON from the portal
def parse_json(obj: dict) -> tuple:
    """Returns (return_period 'MMYYYY' or '', [documents])."""
    data = obj.get("data", obj)
    doc = data.get("docdata", data)
    out = []

    def tax(d):
        items = d.get("items") or []
        if items:
            return [sum(_d(i.get(k)) for i in items) for k in ("txval", "igst", "cgst", "sgst", "cess")]
        return [_d(d.get(k)) for k in ("txval", "igst", "cgst", "sgst", "cess")]

    for sup in doc.get("b2b") or []:
        for inv in sup.get("inv") or []:
            tx, ig, cg, sg, ce = tax(inv)
            out.append(_doc(sup.get("ctin"), sup.get("trdnm"), "INV", "", inv.get("inum"), inv.get("dt"), inv.get("val"),
                            tx, ig, cg, sg, ce, inv.get("itcavl", "Y"), inv.get("rsn"), inv.get("pos")))
    for sup in doc.get("cdnr") or []:
        for nt in sup.get("nt") or []:
            tx, ig, cg, sg, ce = tax(nt)
            out.append(_doc(sup.get("ctin"), sup.get("trdnm"), "CDN", str(nt.get("typ", "C")).upper()[:1], nt.get("ntnum"),
                            nt.get("dt"), nt.get("val"), tx, ig, cg, sg, ce, nt.get("itcavl", "Y"), nt.get("rsn"), nt.get("pos")))
    return str(data.get("rtnprd", "") or ""), out


# ------------------------------------------------------------------ Excel from the portal
_FIELDS = [("gstin", ("gstin of supplier",)), ("name", ("trade/legal name", "trade name", "legal name")),
           ("number", ("invoice number", "note number")), ("type", ("invoice type", "note type")),
           ("date", ("invoice date", "note date")), ("value", ("invoice value", "note value")),
           ("pos", ("place of supply",)), ("taxable", ("taxable value",)), ("igst", ("integrated tax",)),
           ("cgst", ("central tax",)), ("sgst", ("state/ut tax", "state tax")), ("cess", ("cess",)),
           ("itc", ("itc availability",)), ("reason", ("reason",))]


def _columns(row):
    cols = {}
    for i, cell in enumerate(row):
        text = str(cell or "").strip().lower()
        for field, keys in _FIELDS:
            if field not in cols and any(k in text for k in keys):
                cols[field] = i
    return cols


def parse_sheets(sheets: dict) -> list:
    """sheets: {sheet name: [row tuples]}. Reads the invoice sheet (B2B) and the credit/debit note sheet (B2B-CDNR)."""
    merged = {}
    for name, rows in sheets.items():
        low = name.strip().lower()
        if low == "b2b":
            kind = "INV"
        elif "cdnr" in low and not low.endswith("a") and "reject" not in low:
            kind = "CDN"
        else:
            continue
        cols, start = None, None
        for i, row in enumerate(rows[:25]):
            c = _columns(row)
            if "gstin" in c and "number" in c:
                cols, start = c, i + 1
                break
        if cols is None:
            continue
        get = lambda row, f: row[cols[f]] if f in cols and cols[f] < len(row) else None
        for row in rows[start:]:
            gstin = str(get(row, "gstin") or "").strip().upper()
            if len(gstin) != 15 or not get(row, "number"):
                continue
            ntty = ""
            if kind == "CDN":
                ntty = "D" if "debit" in str(get(row, "type") or "").lower() else "C"
            key = (gstin, kind, norm_number(get(row, "number")))
            d = merged.get(key)
            one = _doc(gstin, get(row, "name"), kind, ntty, get(row, "number"), get(row, "date"), get(row, "value"),
                       get(row, "taxable"), get(row, "igst"), get(row, "cgst"), get(row, "sgst"), get(row, "cess"),
                       get(row, "itc") or "Y", get(row, "reason"), get(row, "pos"))
            if d is None:
                merged[key] = one                              # a bill with several tax rates has several rows
            else:
                for k in ("taxable", "igst", "cgst", "sgst", "cess"):
                    d[k] += one[k]
                d["value"] = max(d["value"], one["value"])
    return list(merged.values())


# ------------------------------------------------------------------ matching
def _sign(doc) -> int:
    """Credit notes reduce credit, everything else adds to it."""
    return -1 if doc.get("kind") == "CDN" and doc.get("ntty", "C") == "C" else 1


def itc_of(doc) -> Decimal:
    return _sign(doc) * (doc["igst"] + doc["cgst"] + doc["sgst"])


def _close(a, b, tol=TOL) -> bool:
    return all(abs(a[k] - b[k]) <= tol for k in ("taxable", "igst", "cgst", "sgst"))


def _diff(book, gst) -> dict:
    return {k: book[k] - gst[k] for k in ("taxable", "igst", "cgst", "sgst")}


def match(books: list, docs: list) -> list:
    """
    books: dicts with gstin, name, number, date, kind ('INV'|'CDN'), taxable, igst, cgst, sgst (+ anything else to show)
    docs : portal documents (from parse_json / parse_sheets). Returns one result row per document.
    """
    results = []
    pool_books = {}
    for b in books:
        pool_books.setdefault((b["gstin"].upper(), b["kind"], norm_number(b["number"])), []).append(b)
    leftover_docs = []
    for g in docs:
        bucket = pool_books.get((g["gstin"], g["kind"], norm_number(g["number"])))
        if bucket:
            b = bucket.pop(0)
            results.append({"status": MATCHED if _close(b, g) else MISMATCH, "book": b, "gst": g, "diff": _diff(b, g)})
        else:
            leftover_docs.append(g)

    remaining = [b for bucket in pool_books.values() for b in bucket]
    for g in leftover_docs:                                      # same supplier, same amounts, number typed differently
        hit = next((b for b in remaining if b["gstin"].upper() == g["gstin"] and b["kind"] == g["kind"] and _close(b, g)
                    and (b["date"] is None or g["date"] is None or abs((b["date"] - g["date"]).days) <= 31)), None)
        if hit:
            remaining.remove(hit)
            results.append({"status": PROBABLE, "book": hit, "gst": g, "diff": _diff(hit, g)})
        else:
            results.append({"status": NOT_IN_BOOKS, "book": None, "gst": g, "diff": None})
    for b in remaining:
        results.append({"status": NOT_IN_2B, "book": b, "gst": None, "diff": None})
    results.sort(key=lambda r: (ORDER.index(r["status"]), (r["gst"] or r["book"])["gstin"], (r["gst"] or r["book"])["number"]))
    return results


def summarize(results: list, period_start: date, period_end: date) -> dict:
    """Input credit figures, using only the books bills dated in the period for the 'at risk' amount."""
    def total(rows, who):
        return sum((itc_of(r[who]) for r in rows), ZERO)
    counts = {s: sum(1 for r in results if r["status"] == s) for s in ORDER}
    in_2b = [r for r in results if r["gst"]]
    eligible = [r for r in in_2b if r["gst"]["itc"] == "Y"]
    in_books_and_2b = [r for r in eligible if r["book"]]
    at_risk = [r for r in results if r["status"] == NOT_IN_2B and r["book"]["date"] and period_start <= r["book"]["date"] <= period_end]
    return {"counts": counts,
            "itc_2b": total(eligible, "gst"),
            "itc_2b_not_allowed": total([r for r in in_2b if r["gst"]["itc"] != "Y"], "gst"),
            "claimable": total(in_books_and_2b, "gst"),
            "missing_in_books": total([r for r in eligible if not r["book"]], "gst"),
            "at_risk": total(at_risk, "book"),
            "mismatch_diff": sum((itc_of(r["book"]) - itc_of(r["gst"]) for r in results if r["status"] == MISMATCH), ZERO)}
