"""
The connection to the GST systems goes through a "provider".

  MockProvider     : pretends to be the GST portal, for testing. Numbers it returns
                     are NOT real and are never registered with GSTN.
  LiveGspProvider  : the real connection through a GST Suvidha Provider (GSP).
                     To be filled in once the company picks a GSP and gets sandbox credentials.

Every provider returns the same simple dictionaries, so the rest of the app does
not care which one is in use. Choose it with GSP_PROVIDER in settings.py.
"""
import base64
import json
import random
from datetime import datetime
from zoneinfo import ZoneInfo

from .einvoice_payload import ewb_valid_till, fy_of, irn_hash

IST = ZoneInfo("Asia/Kolkata")


def _now() -> datetime:
    return datetime.now(IST)


class GspError(Exception):
    """The GST portal or GSP refused the request (or could not be reached)."""

    def __init__(self, message, code=""):
        super().__init__(message)
        self.code = code


class BaseProvider:
    name = "base"
    is_mock = False
    is_test = False   # True when the numbers are not valid for real goods (mock, or a GST test system)

    def generate_irn(self, payload: dict) -> dict:
        """-> {irn, ack_no, ack_date, signed_qr, signed_invoice}"""
        raise NotImplementedError

    def cancel_irn(self, irn: str, reason_code: str, remarks: str) -> dict:
        """-> {irn, cancel_date}"""
        raise NotImplementedError

    def generate_ewb_by_irn(self, payload: dict) -> dict:
        """-> {ewb_no, ewb_date, valid_till}"""
        raise NotImplementedError

    def generate_ewb(self, payload: dict) -> dict:
        """-> {ewb_no, ewb_date, valid_till}  (standalone, no IRN)"""
        raise NotImplementedError

    def cancel_ewb(self, ewb_no: str, reason_code: str, remarks: str) -> dict:
        """-> {ewb_no, cancel_date}"""
        raise NotImplementedError


class MockProvider(BaseProvider):
    name = "mock"
    is_mock = True
    is_test = True

    def generate_irn(self, payload):
        doc = payload["DocDtls"]
        doc_date = datetime.strptime(doc["Dt"], "%d/%m/%Y").date()
        irn = irn_hash(payload["SellerDtls"]["Gstin"], fy_of(doc_date), doc["Typ"], doc["No"])
        now = _now()
        body = {"MOCK": True, "Irn": irn, "DocNo": doc["No"], "TotInvVal": payload["ValDtls"]["TotInvVal"]}
        qr = "MOCK." + base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
        return {"irn": irn, "ack_no": str(random.randint(10 ** 14, 10 ** 15 - 1)),
                "ack_date": now, "signed_qr": qr, "signed_invoice": ""}

    def cancel_irn(self, irn, reason_code, remarks):
        return {"irn": irn, "cancel_date": _now()}

    def _ewb(self, distance):
        now = _now()
        return {"ewb_no": str(random.randint(10 ** 11, 10 ** 12 - 1)), "ewb_date": now,
                "valid_till": ewb_valid_till(now, distance)}

    def generate_ewb_by_irn(self, payload):
        return self._ewb(int(payload.get("Distance") or 0))

    def generate_ewb(self, payload):
        return self._ewb(int(payload.get("transDistance") or 0))

    def cancel_ewb(self, ewb_no, reason_code, remarks):
        return {"ewb_no": ewb_no, "cancel_date": _now()}


def get_provider(company=None) -> BaseProvider:
    """GSP_PROVIDER in settings: 'mock' (default, for testing) or 'sandbox_co_in' (the real connection)."""
    from django.conf import settings

    from . import tenancy
    mode = getattr(settings, "GSP_PROVIDER", "mock")
    if mode == "mock":
        return MockProvider()
    if mode == "sandbox_co_in":
        from .gsp_sandbox import SandboxCoInProvider
        return SandboxCoInProvider.for_company(company or tenancy.current_company(), settings)
    raise GspError(f"Unknown GSP_PROVIDER '{mode}'. Use 'mock' or 'sandbox_co_in'.")
