"""Terminal demo: runs every scenario (mock by default) and prints the trace.

    python run_demo.py            # all scenarios, offline mock
    python run_demo.py --gemini   # same requests against real Gemini
    python run_demo.py --claude   # same requests against real Claude
    python run_demo.py indirect_injection
"""
from __future__ import annotations

import sys

from crm import make_crm
from llm import GeminiLLM, LiveLLM, MockLLM
from orchestrator import run_request
from scenarios import BY_ID, SCENARIOS
from trace_fmt import fmt_event


def main(argv: list[str]) -> None:
    ids = [a for a in argv if not a.startswith("--")] or [s["id"] for s in SCENARIOS]
    crm = make_crm()
    for sid in ids:
        sc = BY_ID[sid]
        crm.reset()
        if "--gemini" in argv:
            llm = GeminiLLM(on_wait=lambda m: print(f"⏳ {m}"))
        elif "--claude" in argv or "--live" in argv:
            llm = LiveLLM()
        else:
            llm = MockLLM(crm, sc["script"])
        print("\n" + "=" * 90 + f"\n{sc['title']}  [{llm.name}]\n{sc['shows']}\n" + "=" * 90)
        print(f"REQUEST: {sc['request']}\n")
        ctx, summary = run_request(llm, crm, sc["request"], on_event=lambda e: print(fmt_event(e)))
        print(f"\nSUMMARY:\n{summary}\n\nSTATS: {ctx.stats}  tainted={ctx.tainted}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1:])
