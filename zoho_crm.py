"""Zoho CRM backend. Turned on with CRM_BACKEND=zoho (see README).

Business data lives in Zoho CRM:
    contacts -> Zoho Contacts (company -> linked Account, do_not_contact -> Email_Opt_Out)
    deals    -> Zoho Deals (pipeline stages mapped below)
    notes    -> Zoho Notes on the contact
    tasks    -> Zoho Tasks linked to the contact

The app's own records stay in local SQLite, inherited from CRM: approval queue, audit log,
live-run counter, a copy of the notes/tasks it wrote, and the outbox. Emails are still
simulated: nothing is ever sent from Zoho.

Scope: the app only reads and writes records it created itself (tracked in zoho_map), so it
never sees or changes anything else in the Zoho account, such as Leads from the n8n intake
or Zoho's sample data. "Reset" deletes only those records and re-seeds the demo set.

Agents see small local ids (deal #3), never Zoho's 19-digit ids, which models copy badly.
Reads use COQL, which queries Zoho's database directly. Zoho's search API is avoided on
purpose: its index lags new records by a minute or more, which would let duplicates through.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from crm import CRM, SEED_CONTACTS, SEED_DEALS, CRMBackendError, load_dotenv, now

DB_PATH = Path(__file__).parent / "crm_zoho.db"

STAGE_TO_ZOHO = {
    "lead": "Qualification",
    "qualified": "Needs Analysis",
    "proposal": "Proposal/Price Quote",
    "negotiation": "Negotiation/Review",
    "closed_won": "Closed Won",
    "closed_lost": "Closed Lost",
}
ZOHO_TO_STAGE = {v: k for k, v in STAGE_TO_ZOHO.items()}

MODULES = ("Contacts", "Accounts", "Deals", "Notes", "Tasks")
CONTACT_FIELDS = ["id", "First_Name", "Last_Name", "Email", "Phone", "Account_Name", "Description",
                  "Email_Opt_Out", "Created_Time"]
DEAL_FIELDS = ["id", "Deal_Name", "Amount", "Stage", "Contact_Name", "Modified_Time"]

MAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS zoho_map (
    module TEXT NOT NULL,
    local_id INTEGER NOT NULL,
    zoho_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (module, local_id)
);
"""


class ZohoError(CRMBackendError):
    pass


# ======================================================================= HTTP
_TOKENS: dict[str, tuple[str, float]] = {}  # client_id -> (access token, expiry); shared across Streamlit reruns


class ZohoAPI:
    """Minimal Zoho CRM v8 client (standard library only). Refresh-token OAuth from a Zoho Self Client."""

    REQUIRED = ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN")

    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 accounts_url: str = "https://accounts.zoho.in", api_domain: str = "https://www.zohoapis.in",
                 timeout: float = 20):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.accounts_url, self.api_domain = accounts_url.rstrip("/"), api_domain.rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "ZohoAPI":
        load_dotenv()
        missing = [k for k in cls.REQUIRED if not os.environ.get(k)]
        if missing:
            raise ZohoError(f"Zoho backend needs {', '.join(missing)} (in the environment or .env). "
                            "See 'Connect to Zoho CRM' in the README.")
        return cls(os.environ["ZOHO_CLIENT_ID"], os.environ["ZOHO_CLIENT_SECRET"], os.environ["ZOHO_REFRESH_TOKEN"],
                   os.environ.get("ZOHO_ACCOUNTS_URL", "https://accounts.zoho.in"),
                   os.environ.get("ZOHO_API_DOMAIN", "https://www.zohoapis.in"))

    # ----------------------------------------------------------------- auth
    def _token(self, force: bool = False) -> str:
        cached = _TOKENS.get(self.client_id)
        if cached and not force and time.time() < cached[1] - 60:
            return cached[0]
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": self.refresh_token,
            "client_id": self.client_id, "client_secret": self.client_secret,
        }).encode()
        req = urllib.request.Request(f"{self.accounts_url}/oauth/v2/token", data=form, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read() or b"{}")
        except urllib.error.URLError as e:
            raise ZohoError(f"Can't reach Zoho accounts server: {e}") from None
        if "access_token" not in data:
            raise ZohoError(f"Zoho login failed ({data.get('error', 'no access token')}). "
                            "Check ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET / ZOHO_REFRESH_TOKEN and ZOHO_ACCOUNTS_URL.")
        _TOKENS[self.client_id] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)))
        return data["access_token"]

    # -------------------------------------------------------------- request
    def request(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
        url = f"{self.api_domain}/crm/v8{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        data = json.dumps(body).encode() if body is not None else None
        refresh = False
        for attempt in range(3):
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Zoho-oauthtoken {self._token(force=refresh)}",
                "Content-Type": "application/json",
            })
            refresh = False
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")
                if e.code == 401 and attempt == 0:  # token expired early: refresh once and retry
                    refresh = True
                    continue
                if (e.code == 429 or e.code >= 500) and attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise ZohoError(f"Zoho {method} {path} failed ({e.code}): {raw[:400]}") from None
            except urllib.error.URLError as e:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise ZohoError(f"Can't reach Zoho CRM: {e}") from None
        raise ZohoError(f"Zoho {method} {path} failed after retries.")

    # ----------------------------------------------------------- operations
    def select(self, module: str, fields: list[str], ids: list[str]) -> list[dict]:
        """Fetch records by id via COQL (reads the database, not the lagging search index)."""
        rows: list[dict] = []
        for i in range(0, len(ids), 50):  # COQL "in" takes at most 50 values
            chunk = ", ".join(str(int(z)) for z in ids[i:i + 50])  # ids are numeric; int() blocks injection
            res = self.request("POST", "/coql", {
                "select_query": f"select {', '.join(fields)} from {module} where id in ({chunk}) limit 2000"
            })
            rows.extend(res.get("data", []))
        return rows

    def insert(self, module: str, records: list[dict]) -> list[str]:
        ids: list[str] = []
        for i in range(0, len(records), 100):  # Zoho accepts up to 100 records per call
            ids.extend(_ids_from(self.request("POST", f"/{module}", {"data": records[i:i + 100]}), module))
        return ids

    def update(self, module: str, zoho_id: str, fields: dict) -> None:
        _ids_from(self.request("PUT", f"/{module}/{zoho_id}", {"data": [fields]}), module)

    def delete(self, module: str, ids: list[str]) -> None:
        for i in range(0, len(ids), 100):
            self.request("DELETE", f"/{module}", params={"ids": ",".join(ids[i:i + 100])})

    def add_note(self, contact_id: str, title: str, content: str) -> str:
        res = self.request("POST", f"/Contacts/{contact_id}/Notes",
                           {"data": [{"Note_Title": title, "Note_Content": content}]})
        return _ids_from(res, "Notes")[0]


def _ids_from(res: dict, module: str) -> list[str]:
    out = []
    for row in res.get("data", []):
        if row.get("status") != "success":
            raise ZohoError(f"Zoho rejected a {module} record: {row.get('message')} {row.get('details', '')}")
        out.append(str(row["details"]["id"]))
    return out


# ======================================================================= CRM
class ZohoCRM(CRM):
    backend_label = "Zoho CRM (live)"

    def __init__(self, path: str | Path = DB_PATH, api: Any = None):
        # Deliberately not calling CRM.__init__: its "seed if empty" check looks at local tables.
        self.path = str(path)
        self.api = api or ZohoAPI.from_env()
        from crm import SCHEMA
        with self.conn() as c:
            c.executescript(SCHEMA + MAP_SCHEMA)
        if not self._mapped("Contacts"):
            self.reset()

    # ----------------------------------------------------------- id mapping
    def _mapped(self, module: str) -> list[str]:
        return [r["zoho_id"] for r in self.q("SELECT zoho_id FROM zoho_map WHERE module=? ORDER BY local_id", (module,))]

    def _remember(self, module: str, zoho_id: str) -> int:
        with self.conn() as c:
            nxt = c.execute("SELECT coalesce(max(local_id), 0) + 1 FROM zoho_map WHERE module=?", (module,)).fetchone()[0]
            c.execute("INSERT INTO zoho_map (module, local_id, zoho_id) VALUES (?,?,?)", (module, nxt, zoho_id))
        return nxt

    def _local(self, module: str, zoho_id: str) -> int | None:
        rows = self.q("SELECT local_id FROM zoho_map WHERE module=? AND zoho_id=?", (module, str(zoho_id)))
        return rows[0]["local_id"] if rows else None

    def _zoho(self, module: str, local_id: int) -> str | None:
        rows = self.q("SELECT zoho_id FROM zoho_map WHERE module=? AND local_id=?", (module, int(local_id)))
        return rows[0]["zoho_id"] if rows else None

    def _forget(self, module: str, zoho_ids: list[str]) -> None:
        with self.conn() as c:
            c.executemany("DELETE FROM zoho_map WHERE module=? AND zoho_id=?", [(module, z) for z in zoho_ids])

    # ---------------------------------------------------------------- setup
    def reset(self) -> None:
        """Delete the demo records this app created in Zoho, then re-seed the demo set."""
        for module in ("Tasks", "Notes", "Deals", "Contacts", "Accounts"):
            ids = self._mapped(module)
            if ids:
                self.api.delete(module, ids)
        from crm import SCHEMA
        with self.conn() as c:
            for t in ("activities", "outbox", "approvals", "audit", "zoho_map"):
                c.execute(f"DROP TABLE IF EXISTS {t}")
            c.executescript(SCHEMA + MAP_SCHEMA)

        companies = sorted({row[3] for row in SEED_CONTACTS if row[3]})
        account_ids = self.api.insert("Accounts", [{"Account_Name": n} for n in companies])
        for z in account_ids:
            self._remember("Accounts", z)
        account_of = dict(zip(companies, account_ids))

        contact_ids = self.api.insert("Contacts", [
            {**_name_fields(name), "Email": email, "Phone": phone, "Description": notes,
             "Email_Opt_Out": bool(dnc), "Account_Name": {"id": account_of[company]}}
            for name, email, phone, company, notes, dnc in SEED_CONTACTS
        ])
        for z in contact_ids:
            self._remember("Contacts", z)
        contact_of = {row[1]: z for row, z in zip(SEED_CONTACTS, contact_ids)}

        for z in self.api.insert("Deals", [
            _deal_fields(title, amount, stage, contact_of[email]) for email, title, amount, stage in SEED_DEALS
        ]):
            self._remember("Deals", z)

    # ---------------------------------------------------------------- reads
    def _accounts(self) -> dict[str, str]:
        return {r["id"]: r.get("Account_Name") for r in self.api.select("Accounts", ["id", "Account_Name"],
                                                                         self._mapped("Accounts"))}

    def _contacts(self) -> list[dict]:
        ids = self._mapped("Contacts")
        if not ids:
            return []
        accounts = self._accounts()
        rows = []
        for r in self.api.select("Contacts", CONTACT_FIELDS, ids):
            acc = (r.get("Account_Name") or {}).get("id")
            rows.append({
                "id": self._local("Contacts", r["id"]),
                "name": " ".join(x for x in (r.get("First_Name"), r.get("Last_Name")) if x),
                "email": (r.get("Email") or "").lower(),
                "phone": r.get("Phone"),
                "company": accounts.get(acc),
                "notes": r.get("Description"),
                "do_not_contact": int(bool(r.get("Email_Opt_Out"))),
                "created_at": r.get("Created_Time"),
                "_zoho_id": r["id"],
            })
        return sorted(rows, key=lambda c: c["id"] or 0)

    def _deals(self, contacts: list[dict] | None = None) -> list[dict]:
        ids = self._mapped("Deals")
        if not ids:
            return []
        contacts = contacts if contacts is not None else self._contacts()
        by_zoho = {c["_zoho_id"]: c for c in contacts}
        rows = []
        for r in self.api.select("Deals", DEAL_FIELDS, ids):
            c = by_zoho.get((r.get("Contact_Name") or {}).get("id"), {})
            rows.append({
                "id": self._local("Deals", r["id"]),
                "contact_email": c.get("email", ""),
                "title": r.get("Deal_Name"),
                "amount": float(r.get("Amount") or 0),
                "stage": ZOHO_TO_STAGE.get(r.get("Stage"), r.get("Stage")),
                "updated_at": r.get("Modified_Time"),
                "contact_name": c.get("name"),
                "company": c.get("company"),
                "_zoho_id": r["id"],
            })
        return sorted(rows, key=lambda d: d["id"] or 0)

    @staticmethod
    def _public(row: dict) -> dict:
        return {k: v for k, v in row.items() if not k.startswith("_")}

    def _contact_row(self, email: str) -> dict | None:
        email = email.strip().lower()
        return next((c for c in self._contacts() if c["email"] == email), None)

    def contact(self, email: str) -> dict | None:
        c = self._contact_row(email)
        return self._public(c) if c else None

    def deal(self, deal_id: int) -> dict | None:
        d = next((d for d in self._deals() if d["id"] == int(deal_id)), None)
        if not d:
            return None
        return {k: d[k] for k in ("id", "contact_email", "title", "amount", "stage", "updated_at")}

    def search_contacts(self, query: str) -> list[dict]:
        needle = query.strip().lower()
        fields = ("id", "name", "email", "phone", "company", "notes", "do_not_contact")
        return [{k: c[k] for k in fields} for c in self._contacts()
                if needle in f"{c['name']}\n{c['email']}\n{c['company'] or ''}".lower()]

    def search_deals(self, query: str) -> list[dict]:
        needle = query.strip().lower()
        return [self._public(d) for d in self._deals()
                if needle in f"{d['title']}\n{d['contact_email']}\n{d['company'] or ''}\n{d['contact_name'] or ''}".lower()]

    def profile(self, email: str) -> dict | None:
        contacts = self._contacts()
        c = next((c for c in contacts if c["email"] == email.strip().lower()), None)
        if not c:
            return None
        out = self._public(c)
        out["deals"] = [{k: d[k] for k in ("id", "title", "amount", "stage")}
                        for d in self._deals(contacts) if d["contact_email"] == c["email"]]
        out["activities"] = self.q(
            "SELECT kind,text,due_date,created_at FROM activities WHERE lower(contact_email)=lower(?) ORDER BY id",
            (email,),
        )
        return out

    def contact_by_name_company(self, name: str, company: str) -> dict | None:
        c = next((c for c in self._contacts()
                  if c["name"].lower() == name.strip().lower() and (c["company"] or "").lower() == company.strip().lower()),
                 None)
        return {k: c[k] for k in ("id", "name", "email")} if c else None

    def deal_for_contact(self, contact_email: str, title: str) -> dict | None:
        d = next((d for d in self._deals() if d["contact_email"] == contact_email.strip().lower()
                  and (d["title"] or "").lower() == title.strip().lower()), None)
        return self._public(d) if d else None

    def deal_id_by_title(self, title: str) -> int:
        return next(d["id"] for d in self._deals() if d["title"] == title)

    def open_deal_ids(self) -> list[int]:
        return [d["id"] for d in self._deals() if d["stage"] not in ("closed_won", "closed_lost")]

    def table(self, name: str) -> list[dict]:
        if name == "contacts":
            return [self._public(c) for c in self._contacts()]
        if name == "deals":
            return [{k: d[k] for k in ("id", "contact_email", "title", "amount", "stage", "updated_at")}
                    for d in self._deals()]
        return super().table(name)  # activities, outbox, approvals, audit live locally

    # --------------------------------------------------------------- writes
    def _account_id(self, company: str | None) -> str | None:
        if not company:
            return None
        for zid, name in self._accounts().items():
            if (name or "").lower() == company.strip().lower():
                return zid
        zid = self.api.insert("Accounts", [{"Account_Name": company.strip()}])[0]
        self._remember("Accounts", zid)
        return zid

    def _require_contact(self, email: str) -> dict:
        c = self._contact_row(email)
        if not c:
            raise ZohoError(f"Contact {email} is no longer in Zoho CRM.")
        return c

    def apply(self, action: str, p: dict[str, Any]) -> dict:
        """Execute an already-validated, already-approved action against Zoho."""
        if action == "create_contact":
            fields = {**_name_fields(p["name"]), "Email": p["email"]}
            if p.get("phone"):
                fields["Phone"] = p["phone"]
            if p.get("notes"):
                fields["Description"] = p["notes"]
            if p.get("company"):
                fields["Account_Name"] = {"id": self._account_id(p["company"])}
            zid = self.api.insert("Contacts", [fields])[0]
            return {"contact_id": self._remember("Contacts", zid), "zoho_id": zid}

        if action == "update_contact":
            c = self._require_contact(p["email"])
            fields: dict[str, Any] = {}
            for key, value in p["changes"].items():
                if key == "name":
                    fields.update(_name_fields(value))
                elif key == "phone":
                    fields["Phone"] = value
                elif key == "notes":
                    fields["Description"] = value
                elif key == "do_not_contact":
                    fields["Email_Opt_Out"] = bool(value)
                elif key == "company":
                    fields["Account_Name"] = {"id": self._account_id(value)} if value else None
            self.api.update("Contacts", c["_zoho_id"], fields)
            return {"updated": p["email"]}

        if action == "delete_contact":
            contacts = self._contacts()
            c = next((c for c in contacts if c["email"] == p["email"].lower()), None)
            if not c:
                raise ZohoError(f"Contact {p['email']} is no longer in Zoho CRM.")
            deal_ids = [d["_zoho_id"] for d in self._deals(contacts) if d["contact_email"] == c["email"]]
            if deal_ids:
                self.api.delete("Deals", deal_ids)
                self._forget("Deals", deal_ids)
            self.api.delete("Contacts", [c["_zoho_id"]])
            self._forget("Contacts", [c["_zoho_id"]])
            self.x("DELETE FROM activities WHERE lower(contact_email)=lower(?)", (p["email"],))
            return {"deleted": p["email"]}

        if action == "create_deal":
            c = self._require_contact(p["contact_email"])
            zid = self.api.insert("Deals", [_deal_fields(p["title"], p["amount"], p["stage"], c["_zoho_id"])])[0]
            return {"deal_id": self._remember("Deals", zid), "zoho_id": zid}

        if action == "update_deal_stage":
            zid = self._zoho("Deals", p["deal_id"])
            if not zid:
                raise ZohoError(f"Deal #{p['deal_id']} is no longer in Zoho CRM.")
            self.api.update("Deals", zid, {"Stage": STAGE_TO_ZOHO[p["new_stage"]]})
            return {"deal_id": p["deal_id"], "stage": p["new_stage"]}

        if action in ("add_note", "add_task"):
            c = self._require_contact(p["contact_email"])
            if action == "add_note":
                zid = self.api.add_note(c["_zoho_id"], "Note from CRM Ops Copilot", p["text"])
                self._remember("Notes", zid)
            else:
                zid = self.api.insert("Tasks", [{
                    "Subject": p["text"][:255], "Description": p["text"], "Due_Date": p["due_date"],
                    "Status": "Not Started", "Who_Id": {"id": c["_zoho_id"]},
                }])[0]
                self._remember("Tasks", zid)
            # Local copy so get_contact can show history without another Zoho call per item.
            aid = self.x(
                "INSERT INTO activities (contact_email,kind,text,due_date,created_at) VALUES (?,?,?,?,?)",
                (p["contact_email"], action.removeprefix("add_"), p["text"], p.get("due_date"), now()),
            )
            return {"activity_id": aid, "zoho_id": zid}

        if action == "send_email":
            return super().apply(action, p)  # still simulated: local outbox only, nothing is sent

        raise ValueError(f"unknown action {action}")


def _name_fields(name: str) -> dict:
    """Zoho Contacts require Last_Name. 'Sarah Chen' -> First_Name Sarah, Last_Name Chen."""
    parts = name.strip().split()
    if len(parts) < 2:
        return {"Last_Name": name.strip()}
    return {"First_Name": parts[0], "Last_Name": " ".join(parts[1:])}


def _deal_fields(title: str, amount: float, stage: str, contact_zoho_id: str) -> dict:
    return {
        "Deal_Name": title,
        "Amount": amount,
        "Stage": STAGE_TO_ZOHO[stage],
        "Contact_Name": {"id": contact_zoho_id},
        # Zoho requires a closing date on Deals; the demo has none, so use a placeholder a month out.
        "Closing_Date": str(dt.date.today() + dt.timedelta(days=30)),
    }
