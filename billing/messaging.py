"""
Send WhatsApp / SMS straight from the app (no clicking Send), through your own provider account.

Keys are NOT kept in the project. They live in one private file in your user folder
(default  ~/messaging_secrets.json , or the path in settings.MESSAGING_SECRETS_FILE / env MESSAGING_SECRETS_FILE).
Create it by running  python setup_messaging.py  in your own terminal.

  WhatsApp : Meta WhatsApp Cloud API.  Free-text messages only reach people who messaged you in the last 24 hours;
             to message anyone else, Meta requires an approved TEMPLATE (set "template" below).
  SMS      : MSG91 "Flow" API. Indian SMS needs a DLT-registered template; MSG91 gives you its template id.

Without this file the app keeps using the click-to-send WhatsApp / SMS links.
"""
import json
import os
import pathlib
import urllib.error
import urllib.request


class MessageError(Exception):
    pass


def secrets_path():
    try:
        from django.conf import settings
        p = getattr(settings, "MESSAGING_SECRETS_FILE", None)
    except Exception:
        p = None
    return pathlib.Path(p or os.environ.get("MESSAGING_SECRETS_FILE") or (pathlib.Path.home() / "messaging_secrets.json"))


def load():
    p = secrets_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def live():
    """Which channels can send directly: {"wa": bool, "sms": bool}."""
    c = load()
    wa, sms = c.get("whatsapp") or {}, c.get("sms") or {}
    return {"wa": bool(wa.get("token") and wa.get("phone_number_id")),
            "sms": bool(sms.get("authkey") and sms.get("template_id"))}


def _post(url, headers, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=dict(headers, **{"Content-Type": "application/json"}), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        raise MessageError(f"Could not reach the provider ({e}).")


def _reason(text):
    try:
        data = json.loads(text)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return err.get("message") or str(err)
        return (data.get("message") if isinstance(data, dict) else None) or text[:200]
    except ValueError:
        return text[:200]


def send(channel, phone, text, name="", amount="", company=""):
    """Send one message. channel is "wa" or "sms"; phone like 919876543210. Raises MessageError with the reason."""
    c = load()
    if channel == "wa":
        cfg = c.get("whatsapp") or {}
        if not live()["wa"]:
            raise MessageError("WhatsApp sending is not set up (run setup_messaging.py).")
        if cfg.get("template"):
            body = {"messaging_product": "whatsapp", "to": phone, "type": "template",
                    "template": {"name": cfg["template"], "language": {"code": cfg.get("language", "en")},
                                 "components": [{"type": "body", "parameters": [{"type": "text", "text": " | ".join(text.split("\n"))[:1000]}]}]}}
        else:
            body = {"messaging_product": "whatsapp", "to": phone, "type": "text", "text": {"body": text[:4000]}}
        status, out = _post(f"https://graph.facebook.com/v20.0/{cfg['phone_number_id']}/messages",
                            {"Authorization": f"Bearer {cfg['token']}"}, body)
        if status >= 300:
            raise MessageError(f"WhatsApp refused it: {_reason(out)}")
        return "WhatsApp message sent."
    if channel == "sms":
        cfg = c.get("sms") or {}
        if not live()["sms"]:
            raise MessageError("SMS sending is not set up (run setup_messaging.py).")
        names = cfg.get("var_names") or ["name", "amount", "company"]
        values = [name, str(amount), company]
        rec = {"mobiles": phone}
        for n, v in zip(names, values):
            rec[n] = v
        body = {"template_id": cfg["template_id"], "recipients": [rec]}
        if cfg.get("sender"):
            body["sender"] = cfg["sender"]
        status, out = _post("https://control.msg91.com/api/v5/flow/", {"authkey": cfg["authkey"]}, body)
        try:
            ok = status < 300 and json.loads(out).get("type") != "error"
        except ValueError:
            ok = status < 300
        if not ok:
            raise MessageError(f"SMS refused it: {_reason(out)}")
        return "SMS sent."
    raise MessageError("Unknown channel.")
