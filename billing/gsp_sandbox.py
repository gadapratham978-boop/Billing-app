"""
Live GST connection through Sandbox (sandbox.co.in), a GST Suvidha Provider with a plain JSON API.
Written from the public documentation at https://developer.sandbox.co.in :

  1. POST /authenticate                                      -> Sandbox access token (24 h)
  2. POST /gst/compliance/e-invoice/tax-payer/authenticate   -> e-invoice session token (about 6 h)
     POST /gst/compliance/e-way-bill/tax-payer/authenticate  -> e-way bill session token (about 6 h)
  3. e-invoice / e-way bill calls with  authorization: <token>  (no "Bearer"),  x-api-key,  x-source

Credentials are read from a JSON file kept OUTSIDE the project (settings.GSP_SECRETS_FILE):
  {"api_key": "...", "api_secret": "...", "environment": "test" | "live",
   "companies": {"36ABCDE1234F1Z5": {"username": "...", "password": "...",
                                     "ewb_username": "...", "ewb_password": "..."}}}
ewb_* are optional; the e-invoice API login normally works for e-way bills too.
"""
import json
import pathlib
import time
from datetime import datetime

from .gsp_providers import IST, BaseProvider, GspError

_SESSION = "__logged_in__"          # marks a taxpayer login whose session Sandbox keeps for us
_TOKENS = {}    # (kind, who, source) -> (token, expires at epoch seconds)
_SOURCE = {}    # gstin -> the IRP ("primary" / "secondary") that last worked
_SOURCES = ("primary", "secondary")

EWB_ERRORS = {
    "212": "Invalid consignee GSTIN",
    "359": "The GSTIN you are logged in with must match the From GSTIN",
    "604": "An e-way bill already exists for this document number. Check the e-way bill portal.",
    "619": "A transporter ID is needed when no vehicle number is given",
    "620": "Invoice value cannot be less than the sum of the items and taxes",
    "702": "The distance between the pincodes is too high or too low",
}


class _Unavailable(Exception):
    """Timeout, connection problem or 5xx: worth trying the other IRP."""


class _AuthExpired(Exception):
    """The session token was refused: log in again once."""


def _dt_iso(text):
    return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)


def _dt_ewb(text):
    return datetime.strptime(text.strip(), "%d/%m/%Y %I:%M:%S %p").replace(tzinfo=IST)


def _now():
    return datetime.now(IST)


class SandboxCoInProvider(BaseProvider):
    name = "sandbox.co.in"
    is_mock = False

    def __init__(self, secrets: dict, gstin: str):
        self.secrets = secrets or {}
        self.gstin = gstin or ""
        self.environment = self.secrets.get("environment", "test")
        # Sandbox keeps test and live on separate addresses, and test keys only work on the test one.
        default = "https://api.sandbox.co.in" if self.environment == "live" else "https://test-api.sandbox.co.in"
        self.base = (self.secrets.get("base_url") or default).rstrip("/")
        self.creds = (self.secrets.get("companies") or {}).get(self.gstin, {})

    @property
    def is_test(self) -> bool:
        return self.environment != "live"

    @classmethod
    def for_company(cls, company, settings):
        path = getattr(settings, "GSP_SECRETS_FILE", "")
        secrets = {}
        if path:
            try:
                secrets = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                secrets = {"_error": f"Cannot read the GST secrets file ({path}): {e}"}
        return cls(secrets, company.gstin if company else "")

    # ------------------------------------------------------------ plumbing
    def _check(self):
        if self.secrets.get("_error"):
            raise GspError(self.secrets["_error"])
        if not (self.secrets.get("api_key") and self.secrets.get("api_secret")):
            raise GspError("The Sandbox API key and secret are not set in the GST secrets file.")
        if not (self.creds.get("username") and self.creds.get("password")):
            raise GspError(f"No GST API login is set for {self.gstin or 'this company'} in the GST secrets file.")

    def _http(self, method, url, headers, body=None):
        import requests
        try:
            r = requests.request(method, url, headers=headers, json=body, timeout=45)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise _Unavailable(str(e))
        if r.status_code >= 500:
            raise _Unavailable(f"HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise GspError(f"Unexpected reply from the GST service (HTTP {r.status_code}).")
        return r.status_code, data

    def _headers(self, token=None, source=None, secret=False):
        h = {"accept": "application/json", "Content-Type": "application/json",
             "x-api-key": self.secrets["api_key"], "x-api-version": "1.0.0"}
        if secret:
            h["x-api-secret"] = self.secrets["api_secret"]
        if token:
            h["authorization"] = token
        if source:
            h["x-source"] = source
        return h

    @staticmethod
    def _message(data, default):
        if isinstance(data, dict):
            return str(data.get("message") or data.get("error") or default)
        return default

    def _sandbox_token(self):
        key = ("jwt", self.secrets["api_key"], "")
        cached = _TOKENS.get(key)
        if cached and cached[1] > time.time() + 600:
            return cached[0]
        status, data = self._http("POST", f"{self.base}/authenticate", self._headers(secret=True))
        inner = data.get("data") if isinstance(data, dict) else None
        token = (inner or {}).get("access_token") or (data or {}).get("access_token")
        if not token:
            raise GspError("Sandbox refused the API key and secret: " + self._message(data, "no token returned."))
        _TOKENS[key] = (token, time.time() + 23 * 3600)
        return token

    def _taxpayer_token(self, kind, source):
        key = (kind, self.gstin, source)
        cached = _TOKENS.get(key)
        if cached and cached[1] > time.time() + 600:
            return self._sandbox_token() if cached[0] == _SESSION else cached[0]
        user = self.creds["username"] if kind == "einv" else self.creds.get("ewb_username") or self.creds["username"]
        pwd = self.creds["password"] if kind == "einv" else self.creds.get("ewb_password") or self.creds["password"]
        path = "/gst/compliance/e-invoice/tax-payer/authenticate" if kind == "einv" \
            else "/gst/compliance/e-way-bill/tax-payer/authenticate"
        if kind == "einv":
            # Sandbox requires the 'force' query parameter on every e-invoice login
            path += "?force=true" if cached else "?force=false"
        status, data = self._http("POST", self.base + path, self._headers(self._sandbox_token(), source),
                                  {"username": user, "password": pwd, "gstin": self.gstin})
        inner = (data or {}).get("data") or {}
        token = inner.get("access_token")
        if not token and (inner.get("Status") == 1 or str(inner.get("status")) == "1"):
            token = _SESSION            # logged in: Sandbox now holds the session, later calls use Sandbox's own token
        if not token:
            raise GspError("The GST portal refused the API login. Check the username and password on the "
                           + ("e-invoice" if kind == "einv" else "e-way bill") + " portal: "
                           + self._first_error(data))
        expiry = inner.get("expiry")
        _TOKENS[key] = (token, expiry / 1000 if expiry else time.time() + 5 * 3600)
        return self._sandbox_token() if token == _SESSION else token

    def _call(self, method, path, kind, source, body=None):
        token = self._taxpayer_token(kind, source)
        status, data = self._http(method, self.base + path, self._headers(token, source), body)
        if status in (401, 403) or (isinstance(data, dict) and data.get("code") in (401, 403)):
            _TOKENS.pop((kind, self.gstin, source), None)
            raise _AuthExpired()
        return data

    def _run(self, kind, method, path, body=None):
        """Run a call on the IRP that worked last, fall back to the other, and re-login once if needed."""
        self._check()
        order = list(_SOURCES)
        preferred = _SOURCE.get(self.gstin)
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)
        last = None
        for source in order:
            for attempt in (1, 2):
                try:
                    data = self._call(method, path, kind, source, body)
                    _SOURCE[self.gstin] = source
                    return data
                except _AuthExpired:
                    if attempt == 2:
                        raise GspError("The GST service rejected the login twice. Check the API credentials.")
                except _Unavailable as e:
                    last = e
                    break
        raise GspError(f"The GST service could not be reached ({last}). Try again in a few minutes.")

    @staticmethod
    def _first_error(data):
        inner = (data or {}).get("data") if isinstance(data, dict) else None
        if isinstance(inner, dict):
            errs = inner.get("ErrorDetails")
            if errs:
                return "; ".join(f"{e.get('ErrorCode')}: {e.get('ErrorMessage')}" for e in errs)
            err = inner.get("error")
            if isinstance(err, dict) and err.get("errorCodes"):
                codes = [c.strip() for c in str(err["errorCodes"]).split(",") if c.strip()]
                text = "; ".join(f"{c}: {EWB_ERRORS.get(c, 'see the e-way bill error list')}" for c in codes)
                return text + (f" ({inner['info'].strip(', ')})" if inner.get("info") else "")
        return SandboxCoInProvider._message(data, "no details were returned.")

    def _einv_data(self, data):
        inner = (data or {}).get("data") or {}
        if inner.get("Status") == 1 and inner.get("Data"):
            return inner["Data"]
        for info in inner.get("InfoDtls") or []:
            if info.get("InfCd") == "DUPIRN" and isinstance(info.get("Desc"), dict):
                return {"_duplicate": info["Desc"]}
        raise GspError(self._first_error(data))

    # ------------------------------------------------------------ e-invoice
    def generate_irn(self, payload):
        data = self._run("einv", "POST", "/gst/compliance/e-invoice/tax-payer/invoice", payload)
        res = self._einv_data(data)
        if "_duplicate" in res:    # already registered (e.g. an earlier attempt timed out): recover it
            dup = res["_duplicate"]
            try:
                res = self._einv_data(self._run("einv", "GET", f"/gst/compliance/e-invoice/tax-payer/invoice/{dup['Irn']}"))
            except GspError:
                res = {}
            res.setdefault("Irn", dup["Irn"])
            res.setdefault("AckNo", dup["AckNo"])
            res.setdefault("AckDt", dup["AckDt"])
        return {"irn": res["Irn"], "ack_no": str(res["AckNo"]), "ack_date": _dt_iso(res["AckDt"]),
                "signed_qr": res.get("SignedQRCode", ""), "signed_invoice": res.get("SignedInvoice", "")}

    def cancel_irn(self, irn, reason_code, remarks):
        data = self._run("einv", "POST", f"/gst/compliance/e-invoice/tax-payer/invoice/{irn}/cancel",
                         {"Irn": irn, "CnlRsn": str(reason_code), "CnlRem": (remarks or "Cancelled")[:100]})
        res = self._einv_data(data)
        return {"irn": irn, "cancel_date": _dt_iso(res["CancelDate"]) if res.get("CancelDate") else _now()}

    def generate_ewb_by_irn(self, payload):
        data = self._run("einv", "POST", f"/gst/compliance/e-invoice/tax-payer/invoice/{payload['Irn']}/e-way-bill", payload)
        res = self._einv_data(data)
        if "_duplicate" in res or not res.get("EwbNo"):
            raise GspError("The IRP did not return an e-way bill number. Check the e-way bill portal.")
        return {"ewb_no": str(res["EwbNo"]), "ewb_date": _dt_iso(res["EwbDt"]),
                "valid_till": _dt_iso(res["EwbValidTill"])}

    # ------------------------------------------------------------ e-way bill (no IRN)
    def generate_ewb(self, payload):
        data = self._run("ewb", "POST", "/gst/compliance/e-way-bill/consignor/bill", payload)
        inner = (data or {}).get("data") or {}
        if str(inner.get("status")) != "1" or not inner.get("data"):
            raise GspError(self._first_error(data))
        res = inner["data"]
        return {"ewb_no": str(res["ewayBillNo"]), "ewb_date": _dt_ewb(res["ewayBillDate"]),
                "valid_till": _dt_ewb(res["validUpto"])}

    def cancel_ewb(self, ewb_no, reason_code, remarks):
        data = self._run("ewb", "POST", f"/gst/compliance/e-way-bill/consignor/bill/{ewb_no}/cancel",
                         {"ewbNo": int(ewb_no), "cancelRsnCode": int(reason_code), "cancelRmrk": (remarks or "Cancelled")[:50]})
        inner = (data or {}).get("data") or {}
        if str(inner.get("status")) != "1":
            raise GspError(self._first_error(data))
        when = (inner.get("data") or {}).get("cancelDate")
        try:
            cancel_date = _dt_ewb(when) if when else _now()
        except ValueError:
            cancel_date = _now()
        return {"ewb_no": str(ewb_no), "cancel_date": cancel_date}
