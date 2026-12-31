"""
Glue between bills in the database and the GST provider (mock now, live GSP later).
Every call to the GST side is written to ComplianceLog, successful or not.
"""
import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from . import einvoice_payload as pl
from . import tenancy
from .gsp_providers import GspError, get_provider
from .models import Company, ComplianceLog, Invoice

IRN_REASONS = [("1", "Duplicate"), ("2", "Data entry mistake"), ("3", "Order cancelled"), ("4", "Others")]
EWB_REASONS = [("1", "Duplicate"), ("2", "Order cancelled"), ("3", "Data entry mistake"), ("4", "Others")]
WITHIN_24H = timedelta(hours=24)


def _log(invoice, action, provider, request, response, error, user):
    ComplianceLog.objects.create(
        invoice=invoice, action=action, success=not error, provider=provider.name,
        request_json=request,
        response_json=json.loads(json.dumps(response, default=str)) if response else None,
        error=error or "", created_by=user)


def _load(invoice):
    invoice = Invoice.objects.select_related("party").get(pk=invoice.pk)
    company = tenancy.current_company()
    if company is None:
        raise ValidationError("No company is selected.")
    return invoice, company, list(invoice.lines.select_related("item"))


def _call(provider, action, invoice, user, payload, fn):
    """Run one provider call, log it, and turn a refusal into a readable error."""
    try:
        response = fn()
    except GspError as e:
        _log(invoice, action, provider, payload, None, str(e), user)
        raise ValidationError(f"The GST portal refused this: {e}")
    _log(invoice, action, provider, payload, response, "", user)
    return response


# ------------------------------------------------------------------ e-invoice
def generate_einvoice(invoice, user=None):
    invoice, company, lines = _load(invoice)
    if invoice.status != "POSTED":
        raise ValidationError("Post the bill first.")
    if invoice.irn:
        raise ValidationError("This bill already has an IRN.")
    errors = pl.validate_einvoice(company, invoice, invoice.party, lines)
    if errors:
        raise ValidationError(errors)

    payload = pl.build_irn_payload(company, invoice, invoice.party, lines)
    provider = get_provider()
    r = _call(provider, "IRN_GENERATE", invoice, user, payload, lambda: provider.generate_irn(payload))

    invoice.irn, invoice.ack_no, invoice.ack_date = r["irn"], r["ack_no"], r["ack_date"]
    invoice.signed_qr = r["signed_qr"]
    invoice.save(update_fields=["irn", "ack_no", "ack_date", "signed_qr"])
    return invoice


def cancel_irn(invoice, reason, remarks="", user=None):
    invoice = Invoice.objects.get(pk=invoice.pk)
    if not invoice.irn or invoice.irn_cancelled_at:
        raise ValidationError("There is no active IRN on this bill.")
    if invoice.ewb_no and not invoice.ewb_cancelled_at:
        raise ValidationError("Cancel the e-way bill first.")
    if reason not in dict(IRN_REASONS):
        raise ValidationError("Choose a cancellation reason.")
    if timezone.now() - invoice.ack_date > WITHIN_24H:
        raise ValidationError("An IRN can only be cancelled within 24 hours. After that, issue a credit note.")

    payload = {"Irn": invoice.irn, "CnlRsn": reason, "CnlRem": remarks[:100]}
    provider = get_provider()
    r = _call(provider, "IRN_CANCEL", invoice, user, payload,
              lambda: provider.cancel_irn(invoice.irn, reason, remarks))
    invoice.irn_cancelled_at = r["cancel_date"]
    invoice.save(update_fields=["irn_cancelled_at"])
    return invoice


# ------------------------------------------------------------------ e-way bill
def generate_ewb(invoice, user=None):
    invoice, company, lines = _load(invoice)
    if invoice.status != "POSTED":
        raise ValidationError("Post the bill first.")
    if invoice.ewb_no and not invoice.ewb_cancelled_at:
        raise ValidationError("This bill already has an active e-way bill.")
    by_irn = bool(invoice.irn) and not invoice.irn_cancelled_at
    errors = pl.validate_ewb(company, invoice, invoice.party, lines, by_irn)
    if errors:
        raise ValidationError(errors)

    provider = get_provider()
    if by_irn:
        payload = pl.build_ewb_by_irn_payload(invoice)
        r = _call(provider, "EWB_GENERATE", invoice, user, payload, lambda: provider.generate_ewb_by_irn(payload))
    else:
        payload = pl.build_ewb_payload(company, invoice, invoice.party, lines)
        r = _call(provider, "EWB_GENERATE", invoice, user, payload, lambda: provider.generate_ewb(payload))

    invoice.ewb_no, invoice.ewb_date, invoice.ewb_valid_till = r["ewb_no"], r["ewb_date"], r["valid_till"]
    invoice.ewb_cancelled_at = None
    invoice.save(update_fields=["ewb_no", "ewb_date", "ewb_valid_till", "ewb_cancelled_at"])
    return invoice


def cancel_ewb(invoice, reason, remarks="", user=None):
    invoice = Invoice.objects.get(pk=invoice.pk)
    if not invoice.ewb_no or invoice.ewb_cancelled_at:
        raise ValidationError("There is no active e-way bill on this bill.")
    if reason not in dict(EWB_REASONS):
        raise ValidationError("Choose a cancellation reason.")
    if timezone.now() - invoice.ewb_date > WITHIN_24H:
        raise ValidationError("An e-way bill can only be cancelled within 24 hours of generation.")

    payload = {"ewbNo": invoice.ewb_no, "cancelRsnCode": int(reason), "cancelRmrk": remarks[:50]}
    provider = get_provider()
    r = _call(provider, "EWB_CANCEL", invoice, user, payload,
              lambda: provider.cancel_ewb(invoice.ewb_no, reason, remarks))
    invoice.ewb_cancelled_at = r["cancel_date"]
    invoice.save(update_fields=["ewb_cancelled_at"])
    return invoice


# ------------------------------------------------------------------ for the screen
def status_for(invoice, company) -> dict:
    posted = invoice.status == "POSTED"
    has_irn = bool(invoice.irn) and not invoice.irn_cancelled_at
    has_ewb = bool(invoice.ewb_no) and not invoice.ewb_cancelled_at
    now = timezone.now()
    note = ""
    if not posted:
        note = "Post the bill first."
    elif invoice.invoice_type not in pl.DOC_TYPE:
        note = "E-invoice applies to sale invoices and credit notes only."
    elif not invoice.party.gstin:
        note = "The buyer has no GSTIN (B2C sale), so e-invoice does not apply."
    return {
        "provider_mock": get_provider().is_test,
        "can_einvoice": not note and not invoice.irn,
        "einvoice_note": note,
        "has_irn": has_irn,
        "can_cancel_irn": bool(has_irn and not has_ewb and invoice.ack_date and now - invoice.ack_date <= WITHIN_24H),
        "has_ewb": has_ewb,
        "can_ewb": posted and invoice.invoice_type == "SALE" and not has_ewb,
        "can_cancel_ewb": bool(has_ewb and invoice.ewb_date and now - invoice.ewb_date <= WITHIN_24H),
        "ewb_advised": invoice.total > company.ewb_threshold,
    }


def qr_svg(text: str) -> str:
    """Inline SVG QR code for the printed bill. Needs: pip install segno (optional)."""
    try:
        import segno
    except ImportError:
        return ""
    return segno.make(text, error="m").svg_inline(scale=3, border=1)
