"""
Lets the app send WhatsApp / SMS by itself (no clicking Send).

Run it once in your own terminal, in the project folder:   python setup_messaging.py
You type the keys here. They are hidden as you type and saved in ONE private file in your user folder
(~/messaging_secrets.json), never inside the project. Never paste these keys into a chat.

You need accounts first (you can set up just one of the two):
  WhatsApp : Meta for Developers > WhatsApp Cloud API: gives a permanent access token and a phone number id.
             Message anyone only through an approved template (give its name below); otherwise only people who
             messaged you in the last 24 hours can receive it.
  SMS      : MSG91 account: auth key, plus a DLT-approved Flow template id (variables like name, amount, company).
"""
import getpass
import json
import os
import pathlib

SECRETS = pathlib.Path(os.environ.get("MESSAGING_SECRETS_FILE") or (pathlib.Path.home() / "messaging_secrets.json"))


def ask(label, default="", secret=False):
    shown = f" [{'keep current' if secret and default else default}]" if default else ""
    v = (getpass.getpass(f"{label}{shown}: ") if secret else input(f"{label}{shown}: ")).strip()
    return v or default


def main():
    data = {}
    if SECRETS.exists():
        try:
            data = json.loads(SECRETS.read_text(encoding="utf-8"))
            print(f"Found saved details in {SECRETS}. Press Enter to keep a value.\n")
        except ValueError:
            data = {}
    if ask("Set up WhatsApp sending? (y/N)", "n").lower().startswith("y"):
        wa = data.get("whatsapp", {})
        wa["token"] = ask("  WhatsApp Cloud API access token", wa.get("token", ""), secret=True)
        wa["phone_number_id"] = ask("  Phone number id", wa.get("phone_number_id", ""))
        wa["template"] = ask("  Approved template name (blank = plain text, only for people who messaged you in 24 h)", wa.get("template", ""))
        wa["language"] = ask("  Template language code", wa.get("language", "en"))
        data["whatsapp"] = wa
    if ask("Set up SMS sending (MSG91)? (y/N)", "n").lower().startswith("y"):
        sm = data.get("sms", {})
        sm["authkey"] = ask("  MSG91 auth key", sm.get("authkey", ""), secret=True)
        sm["template_id"] = ask("  Flow template id", sm.get("template_id", ""))
        sm["var_names"] = [v.strip() for v in ask("  Template variable names in order (name, amount, company)",
                                                  ", ".join(sm.get("var_names", ["name", "amount", "company"]))).split(",") if v.strip()]
        sm["sender"] = ask("  Sender id (optional)", sm.get("sender", ""))
        data["sms"] = sm
    SECRETS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(SECRETS, 0o600)
    except OSError:
        pass
    print(f"\nSaved in {SECRETS}. Restart the app (Ctrl+C, then python manage.py runserver).")
    print("You will then see 'Send now' next to WhatsApp / SMS on parties, the cash book and reminders.")


if __name__ == "__main__":
    main()
