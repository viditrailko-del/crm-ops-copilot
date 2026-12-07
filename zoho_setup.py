"""One-time Zoho connection.   Run:  python zoho_setup.py <grant code>

Swaps the short-lived grant code from your Zoho Self Client for a long-lived refresh token,
saves it to .env as ZOHO_REFRESH_TOKEN (never printed), then checks the connection.
ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET must already be in .env. See README: "Connect to Zoho CRM".
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from crm import load_dotenv

ENV = Path(__file__).parent / ".env"


def save_env(key: str, value: str) -> None:
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    lines = [ln for ln in lines if not ln.strip().startswith(f"{key}=")] + [f"{key}={value}"]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    load_dotenv(ENV)
    missing = [k for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET") if not os.environ.get(k)]
    if missing:
        print(f"Add {', '.join(missing)} to {ENV} first.")
        return 2
    accounts = os.environ.get("ZOHO_ACCOUNTS_URL", "https://accounts.zoho.in").rstrip("/")
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": argv[0].strip(),
        "client_id": os.environ["ZOHO_CLIENT_ID"], "client_secret": os.environ["ZOHO_CLIENT_SECRET"],
    }).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{accounts}/oauth/v2/token", data=form, method="POST"),
                                    timeout=20) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.URLError as e:
        print(f"Couldn't reach {accounts}: {e}")
        return 1
    if "refresh_token" not in data:
        hint = " The code expires after a few minutes and works once: generate a new one." \
            if data.get("error") == "invalid_code" else ""
        print(f"Zoho didn't return a refresh token ({data.get('error', 'unknown error')}).{hint}")
        return 1
    save_env("ZOHO_REFRESH_TOKEN", data["refresh_token"])
    os.environ["ZOHO_REFRESH_TOKEN"] = data["refresh_token"]
    print(f"Saved ZOHO_REFRESH_TOKEN to {ENV.name}.")

    from zoho_crm import ZohoAPI, ZohoError
    try:
        ZohoAPI.from_env().request("POST", "/coql", {"select_query": "select id from Contacts where id is not null limit 1"})
    except ZohoError as e:
        print(f"Token saved, but the test query failed: {e}")
        return 1
    print("Connected to Zoho CRM. Set CRM_BACKEND=zoho in .env to use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
