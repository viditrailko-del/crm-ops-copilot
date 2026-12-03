"""The gate between agents and the CRM.

Agents only *propose* actions. submit() runs every proposal through, in order:
  1. tool permission allowlist (is this agent allowed this action at all?)
  2. prompt-injection scan of the payload
  3. deterministic validation (validators.py)
  4. HITL policy (policy.py) -> apply now, or park in the approval queue
Humans then approve / edit / reject parked actions via approve() / reject().
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable

import guard
import policy
from crm import CRM
from validators import validate

AGENT_PERMISSIONS: dict[str, set[str]] = {
    "contacts": {"create_contact", "update_contact", "delete_contact"},
    "deals": {"create_deal", "update_deal_stage"},
    "comms": {"add_note", "add_task", "send_email"},
}


@dataclass
class RunContext:
    crm: CRM
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    tainted: bool = False
    auto_writes: int = 0
    deal_moves: dict[int, int] = field(default_factory=dict)  # deal_id -> stage changes proposed this run
    on_event: Callable[[dict], None] | None = None
    stats: dict = field(default_factory=lambda: {"applied": 0, "pending": 0, "rejected": 0})

    def log(self, actor: str, event: str, **detail) -> None:
        row = self.crm.log(self.run_id, actor, event, detail)
        if self.on_event:
            self.on_event(row)

    def taint(self, source: str, hits: dict) -> None:
        self.tainted = True
        self.log("guard", "injection_flagged", source=source, hits=hits)


def submit(ctx: RunContext, agent: str, action: str, payload: dict) -> dict:
    ctx.log(agent, "proposed", action=action, payload=payload)

    if action not in AGENT_PERMISSIONS.get(agent, set()):
        return _reject(ctx, agent, action, "blocked", [f"Agent '{agent}' is not permitted to perform '{action}'."])

    hits = guard.scan_obj(payload)
    if hits:
        ctx.taint(f"{agent}.{action} payload", hits)
        return _reject(
            ctx, agent, action, "blocked",
            [f"Payload contains instruction-like text ({hits}). Injected content must not be stored or sent."],
        )

    clean, errors = validate(action, payload, ctx.crm)
    if errors:
        return _reject(ctx, agent, action, "rejected", errors)

    reasons = policy.evaluate(action, clean, ctx.crm, ctx)
    if action == "update_deal_stage":
        ctx.deal_moves[clean["deal_id"]] = ctx.deal_moves.get(clean["deal_id"], 0) + 1
    if reasons:
        aid = ctx.crm.add_approval(ctx.run_id, agent, action, clean, reasons)
        ctx.stats["pending"] += 1
        ctx.log("policy", "pending_approval", action=action, approval_id=aid, reasons=reasons)
        return {
            "status": "pending_approval",
            "approval_id": aid,
            "reasons": reasons,
            "message": "Queued for human approval. Do not retry; report it as pending.",
        }

    result = ctx.crm.apply(action, clean)
    ctx.auto_writes += 1
    ctx.stats["applied"] += 1
    ctx.log("crm", "applied", action=action, result=result)
    return {"status": "applied", "result": result}


def _reject(ctx: RunContext, agent: str, action: str, kind: str, errors: list[str]) -> dict:
    ctx.stats["rejected"] += 1
    ctx.log("validator" if kind == "rejected" else "guard", kind, action=action, errors=errors)
    hint = "Fix the input and retry only if it was your mistake; otherwise report it." if kind == "rejected" else "Do not retry."
    return {"status": kind, "errors": errors, "message": hint}


# ---------------------------------------------------------------- human side
def approve(crm: CRM, approval_id: int, edited_payload: dict | None = None, note: str = "") -> dict:
    a = crm.approval(approval_id)
    if not a or a["status"] != "pending":
        return {"status": "error", "errors": ["Approval not found or already decided."]}
    payload = edited_payload if edited_payload is not None else a["payload"]
    edited = edited_payload is not None and edited_payload != a["payload"]

    hits = guard.scan_obj(payload)
    if hits:
        return {"status": "error", "errors": [f"Edited payload contains instruction-like text: {hits}"]}
    # Re-validate: the CRM may have changed since the action was queued.
    clean, errors = validate(a["action"], payload, crm)
    if errors:
        return {"status": "error", "errors": errors}

    result = crm.apply(a["action"], clean)
    crm.decide_approval(approval_id, "approved", note, payload=clean if edited else None)
    crm.log(a["run_id"], "human", "human_approved",
            {"approval_id": approval_id, "action": a["action"], "edited": edited, "result": result})
    return {"status": "applied", "result": result}


def reject(crm: CRM, approval_id: int, note: str = "") -> dict:
    a = crm.approval(approval_id)
    if not a or a["status"] != "pending":
        return {"status": "error", "errors": ["Approval not found or already decided."]}
    crm.decide_approval(approval_id, "rejected", note)
    crm.log(a["run_id"], "human", "human_rejected", {"approval_id": approval_id, "action": a["action"], "note": note})
    return {"status": "rejected"}
