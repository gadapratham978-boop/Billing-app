"""Shows what the app sends to the e-way bill login and what comes back. Prints no key, secret or password."""
import json, os, pathlib, sys
sys.path.insert(0, ".")
from billing.gsp_sandbox import SandboxCoInProvider

path = pathlib.Path(os.environ.get("GST_SECRETS_FILE") or (pathlib.Path.home() / "gst_secrets.json"))
secrets = json.loads(path.read_text(encoding="utf-8"))
print("Environment:", secrets.get("environment"))
for gstin, c in (secrets.get("companies") or {}).items():
    p = SandboxCoInProvider(secrets, gstin)
    user = c.get("ewb_username") or c.get("username")
    pwd = c.get("ewb_password") or c.get("password")
    print("\nGSTIN:", gstin)
    print("Username stored: [%s]  (length %d)" % (user, len(user)))
    print("Password length: %d   has spaces at ends: %s" % (len(pwd), pwd != pwd.strip()))
    print("Key prefix:", (secrets.get("api_key") or "")[:9] + "...")
    token = p._sandbox_token()
    print("Sandbox key accepted: yes")
    for source in ("primary", "secondary"):
        status, data = p._http("POST", p.base + "/gst/compliance/e-way-bill/tax-payer/authenticate",
                               p._headers(token, source), {"username": user, "password": pwd, "gstin": gstin})
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data["data"].pop("access_token", None)
        print("\nx-source=%s  HTTP %s" % (source, status))
        print(json.dumps(data, indent=2)[:1500])
