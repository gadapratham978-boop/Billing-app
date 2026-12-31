"""
Links the billing app to the GST system (e-way bill / e-invoice) through Sandbox.

Run it once from the project folder (the one that contains manage.py):

    python setup_gst.py

You type the details here, in your own terminal. Passwords and keys are hidden as you type.
They are saved in ONE private file outside the project (your user folder), and the app is told
where that file is. Run it again any time to add another company or change a value.
"""
import getpass
import json
import os
import pathlib
import re
import sys

sys.path.insert(0, ".")
SETTINGS = pathlib.Path("config") / "settings.py"
SECRETS = pathlib.Path(os.environ.get("GST_SECRETS_FILE") or (pathlib.Path.home() / "gst_secrets.json"))

try:
    from billing import gstin as gstin_check
except Exception:                      # run from the wrong folder
    gstin_check = None


def ask(label, default=None, secret=False, required=True):
    while True:
        shown = f" [{'keep current' if secret else default}]" if default else ""
        text = f"{label}{shown}: "
        value = (getpass.getpass(text) if secret else input(text)).strip()
        if not value and default:
            return default
        if value or not required:
            return value
        print("  This is needed.")


def main():
    if not SETTINGS.exists():
        sys.exit("Run this from the project folder (the one that contains manage.py).")

    data = {}
    if SECRETS.exists():
        try:
            data = json.loads(SECRETS.read_text(encoding="utf-8"))
            print(f"Found your saved details in {SECRETS}. Press Enter to keep a value.\n")
        except ValueError:
            data = {}

    print("1. Your Sandbox account (sandbox.co.in) gives you an API key and an API secret.")
    data["api_key"] = ask("   API key", data.get("api_key"), secret=True)
    data["api_secret"] = ask("   API secret", data.get("api_secret"), secret=True)
    env = ask("   Environment, test or live", data.get("environment", "test")).lower()
    data["environment"] = "live" if env.startswith("l") else "test"
    if data["environment"] == "live":
        print("   LIVE: every e-way bill and e-invoice made from now on is a real government record.")

    print("\n2. The company this login belongs to.")
    while True:
        gstin = ask("   Company GSTIN").upper()
        problem = gstin_check.error_for(gstin) if gstin_check else None
        if not problem:
            break
        print("  ", problem)
    companies = data.setdefault("companies", {})
    current = companies.get(gstin, {})

    print("\n3. The API login created on the GST portal for this company (the e-way bill / e-invoice API user).")
    entry = {"username": ask("   API username", current.get("username")),
             "password": ask("   API password", current.get("password"), secret=True)}
    if ask("   Is the e-way bill login different from the e-invoice login? (y/N)", "n").lower().startswith("y"):
        entry["ewb_username"] = ask("   E-way bill API username", current.get("ewb_username"))
        entry["ewb_password"] = ask("   E-way bill API password", current.get("ewb_password"), secret=True)
    companies[gstin] = entry

    SECRETS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(SECRETS, 0o600)       # owner only (Linux / Mac)
    except OSError:
        pass

    text = SETTINGS.read_text(encoding="utf-8")
    for name, value in (("GSP_PROVIDER", '"sandbox_co_in"'), ("GSP_SECRETS_FILE", 'r"' + str(SECRETS) + '"')):
        line = f"{name} = {value}"
        if re.search(rf"^{name}\s*=", text, re.M):
            text = re.sub(rf"^{name}\s*=.*$", lambda m: line, text, flags=re.M)
        else:
            text += ("" if text.endswith("\n") else "\n") + line + "\n"
    SETTINGS.write_text(text, encoding="utf-8")

    print(f"\nDone. Your details are saved in {SECRETS} (outside the project).")
    print("Companies set up:", ", ".join(companies))
    print("\nNext:  pip install requests   then restart the site (Ctrl+C, then: python manage.py runserver)")
    print("Then open a posted sale bill and use 'Generate e-way bill'.")


if __name__ == "__main__":
    main()
