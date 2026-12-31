"""
Builds the JSON that the GST systems expect, and checks it BEFORE sending.
Pure Python (no Django), so it can be unit-tested on its own.

  * e-invoice (IRN)  : NIC e-invoice schema INV-01, version 1.1
  * e-way bill       : by IRN (when an IRN exists) or standalone

Exact field names can differ slightly between GSPs. Confirm each against the
GSP's sandbox documentation before going live.
"""
import hashlib
import math
import re
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
DOCNO_RE = re.compile(r"^[A-Za-z1-9][A-Za-z0-9/-]{0,15}$")
VEHICLE_RE = re.compile(r"^[A-Z]{2}[0-9]{1,2}[A-Z]{0,3}[0-9]{4}$")
PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
HSN_RE = re.compile(r"^[0-9]{4,8}$")

DOC_TYPE = {"SALE": "INV", "SALE_RETURN": "CRN"}          # types we can e-invoice
UQC = {"PCS": "PCS", "DZN": "DOZ", "SET": "SET", "MTR": "MTR", "KGS": "KGS"}  # GST unit codes


# ------------------------------------------------------------------ small helpers
def _f(value, places=2) -> float:
    q = Decimal(1).scaleb(-places)
    return float(Decimal(value).quantize(q, ROUND_HALF_UP))


def _d(d) -> str:
    return d.strftime("%d/%m/%Y")


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "")}


def _digits(s) -> str:
    return re.sub(r"\D", "", s or "")


def fy_of(d) -> str:
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def irn_hash(supplier_gstin: str, fy: str, doc_type: str, doc_no: str) -> str:
    """The IRN is a SHA-256 of seller GSTIN + financial year + document type + number."""
    return hashlib.sha256(f"{supplier_gstin}{fy}{doc_type}{doc_no}".encode()).hexdigest()


def vehicle_clean(v) -> str:
    return re.sub(r"[\s-]", "", (v or "").upper())


def ewb_valid_till(generated_at: datetime, distance_km: int) -> datetime:
    """Approximate: 1 day per 200 km (or part), ending at midnight. The portal's own value is final."""
    days = max(1, math.ceil((distance_km or 100) / 200))
    return datetime.combine((generated_at + timedelta(days=days)).date(), time(23, 59, 59),
                            tzinfo=generated_at.tzinfo)


# ------------------------------------------------------------------ validation
def _ship_present(inv) -> bool:
    return bool(inv.ship_to_name or inv.ship_to_address or inv.ship_to_gstin)


def validate_einvoice(company, invoice, party, lines) -> list:
    e = []
    if invoice.invoice_type not in DOC_TYPE:
        e.append("E-invoice is supported for sale invoices and credit notes only.")
    if not GSTIN_RE.match(company.gstin or ""):
        e.append("Company GSTIN is not valid (fix it in Admin > Company).")
    elif company.gstin[:2] != company.state_code:
        e.append("Company state code does not match the first 2 digits of its GSTIN.")
    if not PIN_RE.match(company.pincode or ""):
        e.append("Company pincode must be 6 digits.")
    if len((company.city or "").strip()) < 3:
        e.append("Company city must be at least 3 characters.")

    if not party.gstin:
        e.append("The buyer has no GSTIN. E-invoice is only for registered (B2B) buyers.")
    elif not GSTIN_RE.match(party.gstin):
        e.append(f"Buyer GSTIN '{party.gstin}' is not valid.")
    elif party.gstin[:2] != party.state_code:
        e.append("Buyer state code does not match the first 2 digits of the buyer's GSTIN.")
    if not PIN_RE.match(party.pincode or ""):
        e.append("Buyer pincode must be 6 digits (edit the party).")
    if len((party.city or "").strip()) < 3:
        e.append("Buyer city must be at least 3 characters (edit the party).")
    if not (party.address_line or "").strip():
        e.append("Buyer address is missing (edit the party).")

    if not invoice.number or not DOCNO_RE.match(invoice.number):
        e.append("Bill number must be 1-16 characters (letters, digits, / or -) and not start with 0.")
    if not lines:
        e.append("The bill has no item lines.")
    for n, l in enumerate(lines, 1):
        if not HSN_RE.match(l.hsn_code or ""):
            e.append(f"Line {n}: HSN code must be 4 to 8 digits.")
        if l.unit not in UQC:
            e.append(f"Line {n}: unit {l.unit} has no GST unit code.")

    if _ship_present(invoice):
        sg = (invoice.ship_to_gstin or "").strip().upper()
        if sg:
            if sg == (party.gstin or ""):
                e.append("Ship-to GSTIN is the same as the buyer's. Leave ship-to blank if goods go to the buyer.")
            elif sg != "URP" and not GSTIN_RE.match(sg):
                e.append("Ship-to GSTIN is not valid (use URP for an unregistered consignee).")
            elif sg != "URP" and invoice.ship_to_state_code and sg[:2] != invoice.ship_to_state_code:
                e.append("Ship-to state code does not match the ship-to GSTIN.")
        if not invoice.ship_to_name:
            e.append("Ship-to name is missing.")
        if not invoice.ship_to_address:
            e.append("Ship-to address is missing.")
        if len((invoice.ship_to_city or "").strip()) < 3:
            e.append("Ship-to city must be at least 3 characters.")
        if not PIN_RE.match(invoice.ship_to_pincode or ""):
            e.append("Ship-to pincode must be 6 digits.")
        if not (invoice.ship_to_state_code or "").isdigit():
            e.append("Ship-to state code is missing.")
    return e


def validate_ewb(company, invoice, party, lines, by_irn: bool) -> list:
    e = []
    veh = vehicle_clean(invoice.vehicle_no)
    if not veh and not invoice.transporter_gstin:
        e.append("Enter a vehicle number or a transporter ID.")
    if veh and len(veh) < 7:
        e.append("Vehicle number is too short (the e-way bill system needs at least 7 characters).")
    if veh and not VEHICLE_RE.match(veh):
        e.append("Vehicle number format looks wrong (example: TS09AB1234).")
    if invoice.transporter_gstin and not re.fullmatch(r"[A-Za-z0-9]{15}", invoice.transporter_gstin):
        e.append("Transporter ID must be 15 letters/digits (a GSTIN or a transporter enrolment ID).")
    if invoice.lr_date and not invoice.lr_no:
        e.append("LR date given without an LR number.")
    if not (0 <= int(invoice.distance_km or 0) <= 4000):
        e.append("Distance must be between 0 and 4000 km.")
    if invoice.invoice_type != "SALE":
        e.append("E-way bill is only supported for sale invoices here.")
    if not by_irn:  # standalone: the portal needs full addresses
        if not GSTIN_RE.match(company.gstin or ""):
            e.append("Company GSTIN is not valid.")
        if not PIN_RE.match(company.pincode or ""):
            e.append("Company pincode must be 6 digits.")
        dest_pin = invoice.ship_to_pincode if _ship_present(invoice) else party.pincode
        if not PIN_RE.match(dest_pin or ""):
            e.append("Destination pincode must be 6 digits.")
        for n, l in enumerate(lines, 1):
            if not HSN_RE.match(l.hsn_code or ""):
                e.append(f"Line {n}: HSN code must be 4 to 8 digits.")
    return e


# ------------------------------------------------------------------ payload builders
def _item_desc(l) -> str:
    return (l.item.name + (f" {l.description}" if l.description else ""))[:300]


def build_irn_payload(company, invoice, party, lines) -> dict:
    items = []
    for n, l in enumerate(lines, 1):
        gross = (Decimal(l.qty) * Decimal(l.rate)).quantize(Decimal("0.01"), ROUND_HALF_UP)
        taxable = Decimal(l.taxable_value)
        items.append({
            "SlNo": str(n), "PrdDesc": _item_desc(l), "IsServc": "N", "HsnCd": l.hsn_code,
            "Qty": _f(l.qty, 3), "Unit": UQC[l.unit], "UnitPrice": _f(l.rate),
            "TotAmt": _f(gross), "Discount": _f(gross - taxable),
            "PreTaxVal": _f(taxable), "AssAmt": _f(taxable), "GstRt": _f(l.gst_rate),
            "IgstAmt": _f(l.igst_amount), "CgstAmt": _f(l.cgst_amount), "SgstAmt": _f(l.sgst_amount),
            "TotItemVal": _f(l.line_total)})

    seller = _clean({
        "Gstin": company.gstin, "LglNm": company.name[:100], "Addr1": company.address_line[:100],
        "Loc": company.city[:50], "Pin": int(company.pincode), "Stcd": company.state_code,
        "Ph": _digits(company.phone) if 6 <= len(_digits(company.phone)) <= 12 else None,
        "Em": company.email or None})
    buyer = _clean({
        "Gstin": party.gstin, "LglNm": party.name[:100], "Pos": invoice.place_of_supply,
        "Addr1": party.address_line[:100], "Loc": party.city[:50], "Pin": int(party.pincode),
        "Stcd": party.state_code,
        "Ph": _digits(party.phone) if 6 <= len(_digits(party.phone)) <= 12 else None,
        "Em": party.email or None})

    payload = {
        "Version": "1.1",
        "TranDtls": {"TaxSch": "GST", "SupTyp": "B2B",
                     "RegRev": "Y" if invoice.reverse_charge else "N", "IgstOnIntra": "N"},
        "DocDtls": {"Typ": DOC_TYPE[invoice.invoice_type], "No": invoice.number, "Dt": _d(invoice.date)},
        "SellerDtls": seller,
        "BuyerDtls": buyer,
        "ItemList": items,
        "ValDtls": {"AssVal": _f(invoice.taxable_value), "CgstVal": _f(invoice.cgst),
                    "SgstVal": _f(invoice.sgst), "IgstVal": _f(invoice.igst),
                    "RndOffAmt": _f(invoice.round_off), "TotInvVal": _f(invoice.total)},
    }
    adj = Decimal(invoice.adjustment or 0)
    if adj > 0:                                   # extra amount charged on the bill
        payload["ValDtls"]["OthChrg"] = _f(adj)
    elif adj < 0:                                 # amount taken off the bill total
        payload["ValDtls"]["Disc"] = _f(-adj)
    if _ship_present(invoice):
        payload["ShipDtls"] = _clean({
            "Gstin": (invoice.ship_to_gstin or "").strip().upper() or None,
            "LglNm": invoice.ship_to_name[:100], "Addr1": invoice.ship_to_address[:100],
            "Loc": invoice.ship_to_city[:50], "Pin": int(invoice.ship_to_pincode),
            "Stcd": invoice.ship_to_state_code})
    return payload


def build_ewb_by_irn_payload(invoice) -> dict:
    veh = vehicle_clean(invoice.vehicle_no)
    return _clean({
        "Irn": invoice.irn, "Distance": int(invoice.distance_km or 0), "TransMode": "1",
        "TransId": (invoice.transporter_gstin or "").upper(),
        "TransName": (invoice.transporter_name or "")[:100],
        "TransDocNo": invoice.lr_no,
        "TransDocDt": _d(invoice.lr_date) if invoice.lr_date else None,
        "VehNo": veh, "VehType": "R" if veh else None})


def build_ewb_payload(company, invoice, party, lines) -> dict:
    """Standalone e-way bill (used when no e-invoice/IRN exists for the bill)."""
    ship = _ship_present(invoice)
    veh = vehicle_clean(invoice.vehicle_no)
    igst = invoice.is_igst
    items = []
    for l in lines:
        rate = Decimal(l.gst_rate)
        items.append({
            "productName": l.item.name[:100], "productDesc": _item_desc(l)[:100],
            "hsnCode": int(l.hsn_code), "quantity": _f(l.qty, 3), "qtyUnit": UQC[l.unit],
            "taxableAmount": _f(l.taxable_value),
            "cgstRate": 0 if igst else _f(rate / 2), "sgstRate": 0 if igst else _f(rate / 2),
            "igstRate": _f(rate) if igst else 0, "cessRate": 0})
    to_state = invoice.ship_to_state_code if ship and invoice.ship_to_state_code else party.state_code
    # With ship-to, toGstin stays the buyer (bill-to) and the delivery address is the ship-to address.
    # GSTN's proposed extra Ship-to GSTIN field for this API is on hold; confirm the name with your GSP.
    return _clean({
        "supplyType": "O", "subSupplyType": "1", "docType": "INV",
        "docNo": invoice.number, "docDate": _d(invoice.date),
        "fromGstin": company.gstin, "fromTrdName": company.name[:100],
        "fromAddr1": company.address_line[:120], "fromPlace": company.city[:50],
        "fromPincode": int(company.pincode), "fromStateCode": int(company.state_code),
        "actFromStateCode": int(company.state_code),
        "toGstin": party.gstin or "URP",
        "toTrdName": (invoice.ship_to_name if ship and invoice.ship_to_name else party.name)[:100],
        "toAddr1": (invoice.ship_to_address if ship and invoice.ship_to_address else party.address_line)[:120],
        "toPlace": (invoice.ship_to_city if ship and invoice.ship_to_city else party.city)[:50],
        "toPincode": int(invoice.ship_to_pincode if ship and invoice.ship_to_pincode else party.pincode),
        "toStateCode": int(party.state_code), "actToStateCode": int(to_state),
        "transactionType": 2 if ship else 1,
        "totalValue": _f(invoice.taxable_value), "cgstValue": _f(invoice.cgst),
        "sgstValue": _f(invoice.sgst), "igstValue": _f(invoice.igst), "cessValue": 0,
        "otherValue": _f(invoice.round_off), "totInvValue": _f(invoice.total),
        "transporterId": (invoice.transporter_gstin or "").upper(),
        "transporterName": (invoice.transporter_name or "")[:100],
        "transDocNo": invoice.lr_no,
        "transDocDate": _d(invoice.lr_date) if invoice.lr_date else None,
        "transMode": "1", "transDistance": str(int(invoice.distance_km or 0)),
        "vehicleNo": veh, "vehicleType": "R" if veh else None,
        "itemList": items})
