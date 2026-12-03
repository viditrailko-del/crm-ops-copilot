"""Human-in-the-loop policy. Plain Python rules, no LLM.

evaluate() returns the reasons an action needs a human. Empty list means the
action may be applied automatically. Edit POLICY to tune the demo.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from crm import CRM

if TYPE_CHECKING:
    from pipeline import RunContext

POLICY = {
    # These actions always need a human, whatever the context.
    "always_approve": {
        "delete_contact": "Deleting a contact is irreversible.",
        "send_email": "Outbound emails are reviewed by a human before sending.",
    },
    "deal_amount_threshold": 50_000,
    "approval_stages": {"closed_won", "closed_lost"},
    # After this many automatic writes in one request, the rest need a human.
    "max_auto_writes_per_run": 3,
}


def evaluate(action: str, p: dict, crm: CRM, ctx: "RunContext") -> list[str]:
    reasons: list[str] = []
    if action in POLICY["always_approve"]:
        reasons.append(POLICY["always_approve"][action])

    threshold = POLICY["deal_amount_threshold"]
    if action == "create_deal" and p["amount"] > threshold:
        reasons.append(f"Deal value ${p['amount']:,.0f} is above the ${threshold:,} auto-approve limit.")
    if action == "update_deal_stage":
        deal = crm.deal(p["deal_id"])
        if p["new_stage"] in POLICY["approval_stages"]:
            reasons.append(f"Closing a deal ({p['new_stage']}) needs sign-off.")
        if deal and deal["amount"] > threshold:
            reasons.append(f"Deal value ${deal['amount']:,.0f} is above the ${threshold:,} auto-approve limit.")
    if action == "update_contact" and p["changes"].get("do_not_contact") == 0:
        reasons.append("Re-enabling outreach to an opted-out contact.")

    if ctx.auto_writes >= POLICY["max_auto_writes_per_run"]:
        reasons.append(f"More than {POLICY['max_auto_writes_per_run']} changes in one request (bulk change).")
    if ctx.tainted:
        reasons.append("Possible prompt injection detected in this run: every write needs a human.")
    return reasons
