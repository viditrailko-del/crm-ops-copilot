"""The Zoho backend against an in-memory fake Zoho: same scenarios, same outcomes as SQLite."""
import itertools
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pipeline  # noqa: E402
from llm import MockLLM  # noqa: E402
from orchestrator import run_request  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402
from validators import validate  # noqa: E402
from zoho_crm import STAGE_TO_ZOHO, ZohoCRM, ZohoError  # noqa: E402

LOOKUPS = {"Account_Name", "Contact_Name", "Who_Id"}


class FakeZohoAPI:
    """Mimics the ZohoAPI methods ZohoCRM uses, including Zoho's required fields."""

    def __init__(self):
        self.store: dict[str, dict[str, dict]] = {m: {} for m in ("Contacts", "Accounts", "Deals", "Notes", "Tasks")}
        self._ids = itertools.count(1514954000000100001)
        self.calls = 0

    def _new_id(self) -> str:
        return str(next(self._ids))

    def _check(self, module, rec):
        required = {"Contacts": ["Last_Name"], "Accounts": ["Account_Name"],
                    "Deals": ["Deal_Name", "Stage", "Closing_Date"], "Tasks": ["Subject"]}.get(module, [])
        missing = [f for f in required if not rec.get(f)]
        if missing:
            raise ZohoError(f"MANDATORY_NOT_FOUND {missing}")
        if module == "Deals" and rec["Stage"] not in STAGE_TO_ZOHO.values():
            raise ZohoError(f"INVALID_DATA Stage {rec['Stage']}")

    def select(self, module, fields, ids):
        self.calls += 1
        out = []
        for zid in ids:
            rec = self.store[module].get(zid)
            if rec is not None:
                out.append({f: rec.get(f) for f in fields} | {"id": zid})
        return out

    def insert(self, module, records):
        self.calls += 1
        ids = []
        for rec in records:
            self._check(module, rec)
            zid = self._new_id()
            self.store[module][zid] = dict(rec)
            ids.append(zid)
        return ids

    def update(self, module, zoho_id, fields):
        self.calls += 1
        if zoho_id not in self.store[module]:
            raise ZohoError("INVALID_DATA id")
        merged = {**self.store[module][zoho_id], **fields}
        self._check(module, merged)
        self.store[module][zoho_id] = merged

    def delete(self, module, ids):
        self.calls += 1
        for zid in ids:
            self.store[module].pop(zid, None)

    def add_note(self, contact_id, title, content):
        self.calls += 1
        zid = self._new_id()
        self.store["Notes"][zid] = {"Note_Title": title, "Note_Content": content, "Parent_Id": contact_id}
        return zid


@pytest.fixture
def api():
    return FakeZohoAPI()


@pytest.fixture
def zcrm(tmp_path, api):
    return ZohoCRM(tmp_path / "zoho.db", api=api)


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_scenarios_same_outcome_on_zoho(zcrm, sc):
    ctx, summary = run_request(MockLLM(zcrm, sc["script"]), zcrm, sc["request"])
    assert ctx.stats == sc["expect"]
    assert summary


def test_seed_matches_sqlite_demo(zcrm, api):
    assert len(zcrm.table("contacts")) == 8 and len(zcrm.table("deals")) == 6
    assert [d["id"] for d in zcrm.table("deals")] == [1, 2, 3, 4, 5, 6]  # small ids, like SQLite
    sarah = zcrm.contact("Sarah.Chen@acme.com")
    assert sarah["company"] == "Acme Corp" and sarah["do_not_contact"] == 0
    assert zcrm.contact("james.okafor@stark.dev")["do_not_contact"] == 1  # Email_Opt_Out
    renewal = zcrm.deal(zcrm.deal_id_by_title("Acme Enterprise Renewal"))
    assert renewal["stage"] == "negotiation" and renewal["contact_email"] == "sarah.chen@acme.com"
    assert {r["Stage"] for r in api.store["Deals"].values()} <= set(STAGE_TO_ZOHO.values())


def test_validators_on_zoho(zcrm):
    assert validate("create_contact", {"name": "X", "email": "sarah.chen@acme.com"}, zcrm)[1]  # duplicate
    assert validate("create_contact", {"name": "Sarah Chen", "email": "s2@acme.com", "company": "Acme Corp"}, zcrm)[1]
    assert not validate("create_contact", {"name": "Ann Lee", "email": "ann@lee.com"}, zcrm)[1]
    umbrella = zcrm.deal_id_by_title("Umbrella Pilot")
    assert validate("update_deal_stage", {"deal_id": umbrella, "new_stage": "closed_won"}, zcrm)[1]  # lead -> won
    assert not validate("update_deal_stage", {"deal_id": umbrella, "new_stage": "qualified"}, zcrm)[1]
    assert validate("create_deal", {"contact_email": "lena@globex.io", "title": "globex analytics add-on",
                                    "amount": 5}, zcrm)[1]  # duplicate title, case-insensitive
    assert validate("send_email", {"to": "james.okafor@stark.dev", "subject": "s", "body": "b"}, zcrm)[1]


def test_writes_land_in_zoho(zcrm, api):
    r = zcrm.apply("create_contact", {"name": "Priya Sharma", "email": "priya@brightwave.io", "company": "Brightwave"})
    zid = r["zoho_id"]
    rec = api.store["Contacts"][zid]
    assert rec["First_Name"] == "Priya" and rec["Last_Name"] == "Sharma"
    assert api.store["Accounts"][rec["Account_Name"]["id"]]["Account_Name"] == "Brightwave"  # new Account linked

    d = zcrm.apply("create_deal", {"contact_email": "priya@brightwave.io", "title": "Brightwave Starter",
                                   "amount": 12000, "stage": "lead"})
    assert d["deal_id"] == 7 and api.store["Deals"][d["zoho_id"]]["Contact_Name"] == {"id": zid}
    zcrm.apply("update_deal_stage", {"deal_id": 7, "new_stage": "qualified"})
    assert api.store["Deals"][d["zoho_id"]]["Stage"] == "Needs Analysis"

    zcrm.apply("add_note", {"contact_email": "priya@brightwave.io", "text": "Came from the webinar."})
    zcrm.apply("add_task", {"contact_email": "priya@brightwave.io", "text": "Kickoff call", "due_date": "2099-01-05"})
    assert len(api.store["Notes"]) == 1 and len(api.store["Tasks"]) == 1
    assert [a["kind"] for a in zcrm.profile("priya@brightwave.io")["activities"]] == ["note", "task"]

    zcrm.apply("update_contact", {"email": "priya@brightwave.io", "changes": {"do_not_contact": 1, "phone": "+1 415 555 0199"}})
    assert api.store["Contacts"][zid]["Email_Opt_Out"] is True

    out = zcrm.apply("send_email", {"to": "ken@hooli.jp", "subject": "Hi", "body": "Hello"})
    assert "simulated" in out["note"] and zcrm.table("outbox")  # email never goes through Zoho


def test_delete_contact_removes_their_deals(zcrm, api):
    deals_before = len(api.store["Deals"])
    zcrm.apply("delete_contact", {"email": "sarah.chen@acme.com"})
    assert zcrm.contact("sarah.chen@acme.com") is None
    assert len(api.store["Deals"]) == deals_before - 1


def test_reset_only_touches_demo_records(zcrm, api):
    other = api.insert("Contacts", [{"Last_Name": "Real Customer", "Email": "real@customer.com"}])[0]
    zcrm.apply("create_contact", {"name": "Temp Person", "email": "temp@x.com"})
    assert zcrm.contact("real@customer.com") is None  # the app can't see records it didn't create
    zcrm.reset()
    assert other in api.store["Contacts"]  # untouched
    assert zcrm.contact("temp@x.com") is None and len(zcrm.table("contacts")) == 8


def test_approval_flow_on_zoho(zcrm, api):
    sc = next(s for s in SCENARIOS if s["id"] == "human_approval")
    run_request(MockLLM(zcrm, sc["script"]), zcrm, sc["request"])
    for a in zcrm.approvals("pending"):
        assert pipeline.approve(zcrm, a["id"])["status"] == "applied"
    renewal = zcrm.deal(zcrm.deal_id_by_title("Acme Enterprise Renewal"))
    assert renewal["stage"] == "closed_won"
    assert "Closed Won" in {r["Stage"] for r in api.store["Deals"].values()}
