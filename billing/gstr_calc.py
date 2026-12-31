"""
GSTR-1 data, GSTR-1 JSON, and the GSTR-3B working sheet. Pure Python (no Django).

Invoice dict (built by gst_returns.py):
  type SALE | SALE_RETURN | PURCHASE | PURCHASE_RETURN,  status POSTED | CANCELLED
  number, date, party, gstin (buyer/supplier, "" if unregistered), pos (place of supply),
  supplier_state (purchases), reverse_charge, total,
  lines: [{hsn, uqc, desc, qty, rate, taxable, igst, cgst, sgst, total}]
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .einvoice_payload import GSTIN_RE

ZERO = Decimal("0.00")
TAX = ("taxable", "igst", "cgst", "sgst")
SALE_TYPES = ("SALE", "SALE_RETURN")
PURCHASE_TYPES = ("PURCHASE", "PURCHASE_RETURN")
B2CL_LIMIT_NEW, B2CL_LIMIT_OLD = Decimal("100000"), Decimal("250000")
DOC_NATURE = {"SALE": ("Invoices for outward supply", 1), "SALE_RETURN": ("Credit Note", 5)}


def b2cl_limit(period_start: date) -> Decimal:
    """Inter-state sales to unregistered buyers above this value are listed invoice by invoice (Table 5)."""
    return B2CL_LIMIT_NEW if period_start >= date(2024, 8, 1) else B2CL_LIMIT_OLD


def _by_rate(lines):
    g = {}
    for l in lines:
        a = g.setdefault(l["rate"], dict.fromkeys(TAX, ZERO))
        for k in TAX:
            a[k] += l[k]
    return sorted(g.items())


# =================================================================== GSTR-1
def build_gstr1(invoices, company_state, limit, hsn_min_digits=4) -> dict:
    b2b, b2cl, cdnr, cdnur = [], [], [], []
    b2cs = defaultdict(lambda: dict.fromkeys(TAX, ZERO))
    nil = defaultdict(lambda: ZERO)
    hsn = {True: {}, False: {}}   # True = B2B (registered buyer), False = B2C
    warnings, bad_gstin, short_hsn = [], set(), set()

    for inv in invoices:
        if inv["type"] not in SALE_TYPES or inv["status"] != "POSTED":
            continue
        sign = 1 if inv["type"] == "SALE" else -1
        reg = bool(inv["gstin"])
        inter = inv["pos"] != company_state
        if reg and not GSTIN_RE.match(inv["gstin"]):
            bad_gstin.add(inv["gstin"])

        for l in inv["lines"]:                                   # Table 12: HSN summary (net of notes)
            if not (l["hsn"].isdigit() and len(l["hsn"]) >= hsn_min_digits):
                short_hsn.add(l["hsn"] or "(blank)")
            row = hsn[reg].setdefault((l["hsn"], l["uqc"], l["rate"]), {
                "hsn": l["hsn"], "desc": l["desc"], "uqc": l["uqc"], "rate": l["rate"],
                "qty": ZERO, "value": ZERO, "taxable": ZERO, "igst": ZERO, "cgst": ZERO, "sgst": ZERO})
            row["qty"] += sign * l["qty"]
            row["value"] += sign * l["total"]
            for k in TAX:
                row[k] += sign * l[k]

        for l in inv["lines"]:                                   # Table 8: nil-rated / exempt
            if l["rate"] == 0:
                nil[("INTER" if inter else "INTRA") + ("_B2B" if reg else "_B2C")] += sign * l["taxable"]

        taxed = [l for l in inv["lines"] if l["rate"] > 0]
        if not taxed:
            continue
        for rate, a in _by_rate(taxed):
            base = {"rate": rate, "taxable": a["taxable"], "igst": a["igst"], "cgst": a["cgst"],
                    "sgst": a["sgst"], "cess": ZERO}
            if reg:
                row = {"gstin": inv["gstin"], "name": inv["party"], "number": inv["number"], "date": inv["date"],
                       "value": inv["total"], "pos": inv["pos"],
                       "rchrg": "Y" if inv["reverse_charge"] else "N", **base}
                (b2b if sign == 1 else cdnr).append(
                    row if sign == 1 else {**row, "note_type": "C"})
            elif inter and inv["total"] > limit:
                row = {"name": inv["party"], "number": inv["number"], "date": inv["date"],
                       "value": inv["total"], "pos": inv["pos"], **base}
                (b2cl if sign == 1 else cdnur).append(row)
            else:                                                # consolidated: small B2C, and returns netted off
                key = ("INTER" if inter else "INTRA", inv["pos"], rate)
                for k in TAX:
                    b2cs[key][k] += sign * a[k]

    b2cs_rows = [{"supply": k[0], "pos": k[1], "rate": k[2], **v}
                 for k, v in sorted(b2cs.items()) if any(v[t] != 0 for t in TAX)]
    docs, doc_warnings = _doc_series(invoices)
    warnings += doc_warnings
    if bad_gstin:
        warnings.append("Buyer GSTIN is not in a valid format: " + ", ".join(sorted(bad_gstin)))
    if short_hsn:
        warnings.append(f"HSN code shorter than {hsn_min_digits} digits (or not numeric) on: " + ", ".join(sorted(short_hsn)))

    return {
        "b2b": b2b, "b2cl": b2cl, "b2cs": b2cs_rows, "cdnr": cdnr, "cdnur": cdnur,
        "nil": [{"nature": n, "nil": nil[k]} for n, k in (
            ("Inter-State supplies to registered persons", "INTER_B2B"),
            ("Intra-State supplies to registered persons", "INTRA_B2B"),
            ("Inter-State supplies to unregistered persons", "INTER_B2C"),
            ("Intra-State supplies to unregistered persons", "INTRA_B2C")) if nil[k] != 0],
        "hsn_b2b": sorted(hsn[True].values(), key=lambda r: (r["hsn"], r["rate"])),
        "hsn_b2c": sorted(hsn[False].values(), key=lambda r: (r["hsn"], r["rate"])),
        "docs": docs, "warnings": warnings,
    }


def _doc_series(invoices):
    groups = {}
    for inv in invoices:
        if inv["type"] not in DOC_NATURE or not inv.get("number"):
            continue
        prefix, _, tail = inv["number"].rpartition("/")
        if not tail.isdigit():
            continue
        g = groups.setdefault((inv["type"], prefix), {"nums": {}, "cancelled": 0})
        g["nums"][int(tail)] = inv["number"]
        if inv["status"] == "CANCELLED":
            g["cancelled"] += 1
    rows, warnings = [], []
    for (typ, prefix), g in sorted(groups.items()):
        lo, hi = min(g["nums"]), max(g["nums"])
        missing = [n for n in range(lo, hi + 1) if n not in g["nums"]]
        if missing:
            warnings.append(f"{DOC_NATURE[typ][0]} {prefix}: numbers missing from the series: "
                            + ", ".join(str(n) for n in missing[:10]))
        total = hi - lo + 1
        rows.append({"nature": DOC_NATURE[typ][0], "code": DOC_NATURE[typ][1], "from": g["nums"][lo],
                     "to": g["nums"][hi], "total": total, "cancelled": g["cancelled"],
                     "net": total - g["cancelled"]})
    return rows, warnings


def gstr1_totals(data) -> dict:
    """Taxable value and tax over the invoice tables, with credit notes subtracted."""
    t = dict.fromkeys(TAX, ZERO)
    for table, sign in (("b2b", 1), ("b2cl", 1), ("b2cs", 1), ("cdnr", -1), ("cdnur", -1)):
        for r in data[table]:
            for k in TAX:
                t[k] += sign * r[k]
    return t


# =================================================================== GSTR-1 JSON (offline-tool layout)
def _f(x):
    return float(Decimal(x).quantize(Decimal("0.01")))


def _dt(d):
    return d.strftime("%d-%m-%Y")


def _itm(i, r, igst_only=False):
    det = {"rt": _f(r["rate"]), "txval": _f(r["taxable"]), "iamt": _f(r["igst"])}
    if not igst_only:
        det.update({"camt": _f(r["cgst"]), "samt": _f(r["sgst"])})
    det["csamt"] = 0
    return {"num": i, "itm_det": det}


def _group_docs(rows, key_fn):
    """Rows come one per tax rate; collect them into one entry per document."""
    docs = {}
    for r in rows:
        docs.setdefault(key_fn(r), []).append(r)
    return docs


def gstr1_json(data, gstin, fp) -> dict:
    """fp is the return period, MMYYYY. Check the file in the GST offline tool before uploading."""
    out = {"gstin": gstin, "fp": fp}

    def inv_block(rows, num_key, date_key):
        return _group_docs(rows, lambda r: r[num_key])

    if data["b2b"]:
        by_ctin = defaultdict(list)
        for num, rs in _group_docs(data["b2b"], lambda r: (r["gstin"], r["number"])).items():
            by_ctin[num[0]].append(rs)
        out["b2b"] = [{"ctin": ctin, "inv": [
            {"inum": rs[0]["number"], "idt": _dt(rs[0]["date"]), "val": _f(rs[0]["value"]), "pos": rs[0]["pos"],
             "rchrg": rs[0]["rchrg"], "inv_typ": "R", "itms": [_itm(i, r) for i, r in enumerate(rs, 1)]}
            for rs in docs]} for ctin, docs in by_ctin.items()]
    if data["b2cl"]:
        by_pos = defaultdict(list)
        for num, rs in _group_docs(data["b2cl"], lambda r: r["number"]).items():
            by_pos[rs[0]["pos"]].append(rs)
        out["b2cl"] = [{"pos": pos, "inv": [
            {"inum": rs[0]["number"], "idt": _dt(rs[0]["date"]), "val": _f(rs[0]["value"]),
             "itms": [_itm(i, r, True) for i, r in enumerate(rs, 1)]} for rs in docs]}
            for pos, docs in by_pos.items()]
    if data["b2cs"]:
        out["b2cs"] = [dict({"sply_ty": r["supply"], "rt": _f(r["rate"]), "typ": "OE", "pos": r["pos"],
                             "txval": _f(r["taxable"])},
                            **({"iamt": _f(r["igst"])} if r["supply"] == "INTER"
                               else {"camt": _f(r["cgst"]), "samt": _f(r["sgst"])}), csamt=0)
                       for r in data["b2cs"]]
    if data["cdnr"]:
        by_ctin = defaultdict(list)
        for num, rs in _group_docs(data["cdnr"], lambda r: (r["gstin"], r["number"])).items():
            by_ctin[num[0]].append(rs)
        out["cdnr"] = [{"ctin": ctin, "nt": [
            {"ntty": "C", "nt_num": rs[0]["number"], "nt_dt": _dt(rs[0]["date"]), "val": _f(rs[0]["value"]),
             "pos": rs[0]["pos"], "rchrg": rs[0]["rchrg"], "inv_typ": "R",
             "itms": [_itm(i, r) for i, r in enumerate(rs, 1)]} for rs in docs]}
            for ctin, docs in by_ctin.items()]
    if data["cdnur"]:
        out["cdnur"] = [{"typ": "B2CL", "ntty": "C", "nt_num": rs[0]["number"], "nt_dt": _dt(rs[0]["date"]),
                         "val": _f(rs[0]["value"]), "pos": rs[0]["pos"],
                         "itms": [_itm(i, r, True) for i, r in enumerate(rs, 1)]}
                        for rs in _group_docs(data["cdnur"], lambda r: r["number"]).values()]
    if data["nil"]:
        codes = {"Inter-State supplies to registered persons": "INTRB2B",
                 "Intra-State supplies to registered persons": "INTRAB2B",
                 "Inter-State supplies to unregistered persons": "INTRB2C",
                 "Intra-State supplies to unregistered persons": "INTRAB2C"}
        out["nil"] = {"inv": [{"sply_ty": codes[r["nature"]], "expt_amt": 0, "nil_amt": _f(r["nil"]),
                               "ngsup_amt": 0} for r in data["nil"]]}

    def hsn_rows(rows):
        return [{"num": i, "hsn_sc": r["hsn"], "desc": r["desc"][:30], "uqc": r["uqc"], "qty": float(r["qty"]),
                 "rt": _f(r["rate"]), "val": _f(r["value"]), "txval": _f(r["taxable"]), "iamt": _f(r["igst"]),
                 "camt": _f(r["cgst"]), "samt": _f(r["sgst"]), "csamt": 0} for i, r in enumerate(rows, 1)]
    if data["hsn_b2b"] or data["hsn_b2c"]:
        out["hsn"] = {"hsn_b2b": hsn_rows(data["hsn_b2b"]), "hsn_b2c": hsn_rows(data["hsn_b2c"])}
    if data["docs"]:
        det = defaultdict(list)
        for r in data["docs"]:
            det[(r["code"], r["nature"])].append(
                {"num": len(det[(r["code"], r["nature"])]) + 1, "from": r["from"], "to": r["to"],
                 "totnum": r["total"], "cancel": r["cancelled"], "net_issue": r["net"]})
        out["doc_issue"] = {"doc_det": [{"doc_num": code, "doc_typ": nature, "docs": docs}
                                        for (code, nature), docs in sorted(det.items())]}
    return out


# =================================================================== GSTR-3B working sheet
def utilize_itc(liability: dict, itc: dict):
    """
    Set input credit against tax payable in the order the rules require:
    IGST credit -> IGST, CGST, SGST;  CGST credit -> CGST, IGST;  SGST credit -> SGST, IGST.
    Returns (used[credit][liability], cash_payable, credit_carried_forward).
    """
    liab = {k: max(v, ZERO) for k, v in liability.items()}
    cred = {k: max(v, ZERO) for k, v in itc.items()}
    used = {c: dict.fromkeys(("igst", "cgst", "sgst"), ZERO) for c in ("igst", "cgst", "sgst")}

    def use(c, l):
        amt = min(cred[c], liab[l])
        cred[c] -= amt
        liab[l] -= amt
        used[c][l] += amt

    for c, l in (("igst", "igst"), ("igst", "cgst"), ("igst", "sgst"),
                 ("cgst", "cgst"), ("cgst", "igst"), ("sgst", "sgst"), ("sgst", "igst")):
        use(c, l)
    return used, liab, cred


def build_gstr3b(invoices, company_state, extra_itc=None, extra_blocked=None) -> dict:
    out31a = dict.fromkeys(TAX, ZERO)
    nil_out = ZERO
    unreg = {}
    itc = dict.fromkeys(("igst", "cgst", "sgst"), ZERO)
    blocked = dict.fromkeys(("igst", "cgst", "sgst"), ZERO)
    for k, v in (extra_itc or {}).items():          # input credit from expenses
        itc[k] += v
    for k, v in (extra_blocked or {}).items():
        blocked[k] += v
    nil_in = {"inter": ZERO, "intra": ZERO}

    for inv in invoices:
        if inv["status"] != "POSTED":
            continue
        if inv["type"] in SALE_TYPES:
            sign = 1 if inv["type"] == "SALE" else -1
            inter = inv["pos"] != company_state
            for l in inv["lines"]:
                if l["rate"] > 0:
                    for k in TAX:
                        out31a[k] += sign * l[k]
                    if not inv["gstin"] and inter:
                        u = unreg.setdefault(inv["pos"], {"taxable": ZERO, "igst": ZERO})
                        u["taxable"] += sign * l["taxable"]
                        u["igst"] += sign * l["igst"]
                else:
                    nil_out += sign * l["taxable"]
        elif inv["type"] in PURCHASE_TYPES:
            sign = 1 if inv["type"] == "PURCHASE" else -1
            inter = inv["supplier_state"] != company_state
            for l in inv["lines"]:
                if l["rate"] > 0:
                    target = itc if inv.get("itc_eligible", True) else blocked
                    for k in ("igst", "cgst", "sgst"):
                        target[k] += sign * l[k]
                else:
                    nil_in["inter" if inter else "intra"] += sign * l["taxable"]

    liability = {k: out31a[k] for k in ("igst", "cgst", "sgst")}
    used, cash, carry = utilize_itc(liability, itc)
    return {"t31a": out31a, "t31c": nil_out,
            "t32": [{"pos": p, **v} for p, v in sorted(unreg.items())],
            "t4a5": itc, "t4d": blocked, "t5": nil_in, "liability": liability,
            "itc_used": used, "cash": cash, "carry": carry}


# =================================================================== GST payment: set-off entries
def settlement_plan(liability: dict, itc: dict) -> dict:
    """
    What to book when GST is paid.
      liability / itc: {"igst","cgst","sgst"} amounts (liability from the Output GST ledgers, credit from the Input GST ledgers)
    Returns the credit set-offs [(credit_head, liability_head, amount)] and the cash to pay per head.
    """
    used, cash, carry = utilize_itc(liability, itc)
    setoffs = [(c, l, used[c][l]) for c in ("igst", "cgst", "sgst") for l in ("igst", "cgst", "sgst") if used[c][l] > 0]
    return {"setoffs": setoffs, "cash": {k: v for k, v in cash.items() if v > 0}, "carry": carry,
            "itc_used": sum((a for _, _, a in setoffs), ZERO), "cash_total": sum(cash.values(), ZERO)}


# =================================================================== month-by-month GST summary for a year
def year_summary(month_docs: list, month_extra_itc: list, month_extra_blocked: list, company_state) -> list:
    """
    month_docs: 12 lists of invoice dicts (April..March); month_extra_itc / month_extra_blocked: 12 dicts of expense GST.
    Credit left over is carried to the next month, so the cash figure follows how the portal would work from April.
    """
    carry = dict.fromkeys(("igst", "cgst", "sgst"), ZERO)
    rows = []
    for docs, extra, blocked in zip(month_docs, month_extra_itc, month_extra_blocked):
        credit_in = dict(carry)
        merged = {k: carry[k] + extra.get(k, ZERO) for k in carry}
        t = build_gstr3b(docs, company_state, extra_itc=merged, extra_blocked=blocked)
        out_tax = sum((t["t31a"][k] for k in ("igst", "cgst", "sgst")), ZERO)
        rows.append({"taxable": t["t31a"]["taxable"], "output_tax": out_tax, "itc_new": sum((t["t4a5"][k] for k in carry), ZERO) - sum(credit_in.values(), ZERO),
                     "itc_in": sum(credit_in.values(), ZERO), "cash": sum(t["cash"].values(), ZERO),
                     "carry": sum(t["carry"].values(), ZERO), "nil": t["t31c"]})
        carry = dict(t["carry"])
    return rows
