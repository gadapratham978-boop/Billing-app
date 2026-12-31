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


class LiveGspProvider(BaseProvider):
    """
    Skeleton for the real GSP. Each GSP has its own login and URL style, so this
    is written against the GSP's sandbox documentation once one is chosen.

    Typical steps for every method below:
      1. Log in (client id/secret + the company's GST portal API username/password),
         keep the auth token until it expires.
      2. POST the payload (it is already in the standard GST format).
      3. Convert the reply to the dictionary this class promises, and raise
         GspError(message, code) if the portal returned an error.
    """
    name = "live"

    def __init__(self, config: dict):
        self.config = config or {}

    def _not_ready(self):
        raise GspError("The live GSP connection is not set up yet. Use GSP_PROVIDER = 'mock' for testing.")

    def generate_irn(self, payload): self._not_ready()
    def cancel_irn(self, irn, reason_code, remarks): self._not_ready()
    def generate_ewb_by_irn(self, payload): self._not_ready()
    def generate_ewb(self, payload): self._not_ready()
    def cancel_ewb(self, ewb_no, reason_code, remarks): self._not_ready()


def get_provider() -> BaseProvider:
    from django.conf import settings
    if getattr(settings, "GSP_PROVIDER", "mock") == "mock":
        return MockProvider()
    return LiveGspProvider(getattr(settings, "GSP_CONFIG", {}))
