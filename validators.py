"""Deterministic checks. Plain Python, no LLM.

Every action an agent proposes passes through validate() before it can touch
the CRM. Errors go back to the agent as a tool result so it can fix its own
mistakes (bad email format, wrong stage, ...) and retry.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from crm import CRM, OPEN_STAGES, STAGES

EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")
PHONE_RX = re.compile(r"^\+?[0-9][0-9 ()\-]{6,19}$")
EMAIL_IN_TEXT_RX = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PLACEHOLDER_RX = re.compile(r"\{\{?\s*\w+\s*\}?\}|\[(first name|name|company|your name|date)\]", re.I)

OUR_DOMAIN = "ourcompany.example"  # our own address may appear in email signatures
MAX_DEAL_AMOUNT = 5_000_000

# Pipeline can only move one step forward, or drop to closed_lost from any open stage.
ALLOWED_TRANSITIONS = {
    "lead": {"qualified", "closed_lost"},
    "qualified": {"proposal", "closed_lost"},
    "proposal": {"negotiation", "closed_lost"},
    "negotiation": {"closed_won", "closed_lost"},
    "closed_won": set(),
    "closed_lost": set(),
}
UPDATABLE_CONTACT_FIELDS = {"name", "phone", "company", "notes", "do_not_contact"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateContact(_Strict):
    name: str
    email: str
    phone: str | None = None
    company: str | None = None
    notes: str | None = None


class UpdateContact(_Strict):
    email: str
    changes: dict[str, Any]


class DeleteContact(_Strict):
    email: str


class CreateDeal(_Strict):
    contact_email: str
    title: str
    amount: float
    stage: str = "lead"


class UpdateDealStage(_Strict):
    deal_id: int
    new_stage: str


class AddNote(_Strict):
    contact_email: str
    text: str


class AddTask(_Strict):
    contact_email: str
    text: str
    due_date: str


class SendEmail(_Strict):
    to: str
    subject: str
    body: str


SCHEMAS: dict[str, type[_Strict]] = {
    "create_contact": CreateContact,
    "update_contact": UpdateContact,
    "delete_contact": DeleteContact,
    "create_deal": CreateDeal,
    "update_deal_stage": UpdateDealStage,
    "add_note": AddNote,
    "add_task": AddTask,
    "send_email": SendEmail,
}


def validate(action: str, payload: dict, crm: CRM, today: dt.date | None = None) -> tuple[dict | None, list[str]]:
    """Return (normalized_payload, errors). errors == [] means the action is valid."""
    today = today or dt.date.today()
    schema = SCHEMAS.get(action)
    if schema is None:
        return None, [f"Unknown action '{action}'."]
    try:
        p = schema.model_validate(payload).model_dump(exclude_none=True)
    except ValidationError as e:
        return None, [f"Schema: {'.'.join(map(str, err['loc'])) or 'payload'}: {err['msg']}" for err in e.errors()]

    for key in ("email", "contact_email", "to"):
        if key in p:
            p[key] = p[key].lower()

    errors: list[str] = []
    check = _CHECKS[action]
    check(p, crm, today, errors)
    return (p if not errors else None), errors


# ---------------------------------------------------------------- per action
def _need_contact(email: str, crm: CRM, errors: list[str]) -> dict | None:
    c = crm.contact(email)
    if not c:
        errors.append(f"No contact with email '{email}' exists in the CRM.")
    return c


def _check_phone(phone: str | None, errors: list[str]) -> None:
    if phone and not PHONE_RX.match(phone):
        errors.append(f"Phone '{phone}' is not a valid phone number (7-20 digits, optional +, spaces, dashes).")


def _create_contact(p, crm, today, errors):
    if len(p["name"]) < 2:
        errors.append("Name is required.")
    if not EMAIL_RX.match(p["email"]):
        errors.append(f"Email '{p['email']}' is not a valid email address.")
    _check_phone(p.get("phone"), errors)
    existing = crm.contact(p["email"])
    if existing:
        errors.append(f"Duplicate: contact #{existing['id']} ({existing['name']}) already uses {p['email']}.")
    elif p.get("company"):
        same = crm.q(
            "SELECT id,name,email FROM contacts WHERE lower(name)=lower(?) AND lower(coalesce(company,''))=lower(?)",
            (p["name"], p["company"]),
        )
        if same:
            errors.append(
                f"Possible duplicate: contact #{same[0]['id']} {same[0]['name']} <{same[0]['email']}> at the same company."
            )


def _update_contact(p, crm, today, errors):
    _need_contact(p["email"], crm, errors)
    if not p["changes"]:
        errors.append("No changes given.")
    bad = set(p["changes"]) - UPDATABLE_CONTACT_FIELDS
    if bad:
        errors.append(f"Fields not updatable: {sorted(bad)}. Allowed: {sorted(UPDATABLE_CONTACT_FIELDS)}.")
    _check_phone(p["changes"].get("phone"), errors)
    if "do_not_contact" in p["changes"]:
        p["changes"]["do_not_contact"] = int(bool(p["changes"]["do_not_contact"]))


def _delete_contact(p, crm, today, errors):
    _need_contact(p["email"], crm, errors)


def _create_deal(p, crm, today, errors):
    _need_contact(p["contact_email"], crm, errors)
    if not 3 <= len(p["title"]) <= 120:
        errors.append("Deal title must be 3-120 characters.")
    if not 0 < p["amount"] <= MAX_DEAL_AMOUNT:
        errors.append(f"Deal amount must be between 0 and {MAX_DEAL_AMOUNT:,}.")
    if p["stage"] not in OPEN_STAGES:
        errors.append(f"New deals must start in an open stage {OPEN_STAGES}, got '{p['stage']}'.")
    dup = crm.q(
        "SELECT id FROM deals WHERE lower(contact_email)=lower(?) AND lower(title)=lower(?)",
        (p["contact_email"], p["title"]),
    )
    if dup:
        errors.append(f"Duplicate: deal #{dup[0]['id']} with this title already exists for this contact.")


def _update_deal_stage(p, crm, today, errors):
    deal = crm.deal(p["deal_id"])
    if not deal:
        errors.append(f"No deal with id {p['deal_id']}.")
        return
    if p["new_stage"] not in STAGES:
        errors.append(f"Unknown stage '{p['new_stage']}'. Valid: {STAGES}.")
        return
    allowed = ALLOWED_TRANSITIONS[deal["stage"]]
    if p["new_stage"] not in allowed:
        errors.append(
            f"Illegal stage transition for deal #{deal['id']} '{deal['title']}': {deal['stage']} -> {p['new_stage']}. "
            f"Allowed from {deal['stage']}: {sorted(allowed) or 'none (deal is closed)'}."
        )


def _add_note(p, crm, today, errors):
    _need_contact(p["contact_email"], crm, errors)
    if not 1 <= len(p["text"]) <= 2000:
        errors.append("Note text must be 1-2000 characters.")


def _add_task(p, crm, today, errors):
    _add_note(p, crm, today, errors)
    try:
        due = dt.date.fromisoformat(p["due_date"])
    except ValueError:
        errors.append(f"due_date '{p['due_date']}' must be an ISO date (YYYY-MM-DD).")
        return
    if due < today:
        errors.append(f"due_date {due} is in the past (today is {today}).")
    elif due > today + dt.timedelta(days=365):
        errors.append("due_date must be within the next 365 days.")


def _send_email(p, crm, today, errors):
    c = crm.contact(p["to"])
    if not c:
        errors.append(f"Recipient '{p['to']}' is not a CRM contact. Emails may only go to existing contacts.")
    elif c["do_not_contact"]:
        errors.append(f"{c['name']} is flagged do-not-contact (opted out). Email blocked.")
    if not 1 <= len(p["subject"]) <= 150:
        errors.append("Subject must be 1-150 characters.")
    if not 1 <= len(p["body"]) <= 5000:
        errors.append("Body must be 1-5000 characters.")
    if PLACEHOLDER_RX.search(p["subject"] + " " + p["body"]):
        errors.append("Email contains an unfilled template placeholder like {name} or [Company].")
    leaked = {
        e.lower() for e in EMAIL_IN_TEXT_RX.findall(p["body"])
        if e.lower() != p["to"] and not e.lower().endswith("@" + OUR_DOMAIN)
    }
    if leaked:
        errors.append(f"Body contains other people's email addresses (possible data leak): {sorted(leaked)}.")


_CHECKS = {
    "create_contact": _create_contact,
    "update_contact": _update_contact,
    "delete_contact": _delete_contact,
    "create_deal": _create_deal,
    "update_deal_stage": _update_deal_stage,
    "add_note": _add_note,
    "add_task": _add_task,
    "send_email": _send_email,
}
