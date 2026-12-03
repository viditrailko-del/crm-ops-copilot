"""One-line, human-readable rendering of audit events (used by the CLI and the UI)."""
from __future__ import annotations

import json

ICONS = {
    "request_received": "📨", "injection_flagged": "🛡️", "delegated": "🧭", "task_started": "▶️",
    "read": "🔎", "proposed": "✍️", "applied": "✅", "rejected": "❌", "blocked": "⛔",
    "pending_approval": "⏸️", "agent_report": "📝", "final_summary": "🏁", "refusal": "🚫",
    "human_approved": "👍", "human_rejected": "👎", "step_limit": "⚠️",
}


def _short(obj, n: int = 140) -> str:
    s = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def fmt_event(e: dict) -> str:
    d, ev, actor = e["detail"], e["event"], e["actor"]
    icon = ICONS.get(ev, "•")
    if ev == "request_received":
        msg = f"request ({d.get('mode')} mode)"
    elif ev == "injection_flagged":
        msg = f"PROMPT INJECTION suspected in {d['source']}: {_short(d['hits'])} -> run tainted, all writes need a human"
    elif ev == "delegated":
        msg = f"-> {d['agent']} agent: {_short(d['task'], 110)}"
    elif ev == "task_started":
        msg = "started"
    elif ev == "read":
        msg = f"{d['tool']}({_short(d['input'], 60)})"
    elif ev == "proposed":
        msg = f"proposes {d['action']} {_short(d['payload'], 110)}"
    elif ev == "applied":
        msg = f"APPLIED {d['action']} {_short(d['result'], 80)}"
    elif ev in ("rejected", "blocked"):
        msg = f"{ev.upper()} {d['action']}: {_short('; '.join(d['errors']), 160)}"
    elif ev == "pending_approval":
        msg = f"WAITING FOR HUMAN #{d['approval_id']} {d['action']}: {_short('; '.join(d['reasons']), 140)}"
    elif ev == "agent_report":
        msg = f"report: {_short(d['report'], 160)}"
    elif ev == "final_summary":
        msg = f"done {d['stats']}"
    elif ev in ("human_approved", "human_rejected"):
        msg = f"#{d['approval_id']} {d['action']}" + (" (edited)" if d.get("edited") else "")
    else:
        msg = _short(d)
    return f"{icon} [{actor:<12}] {msg}"
