"""Streamlit demo UI.   Run:  streamlit run app.py"""
from __future__ import annotations

import hmac
import json
import os

import streamlit as st

import pipeline
from crm import CRMBackendError, make_crm
from llm import (GEMINI_MODEL, MODEL, GeminiLLM, LiveLLM, MockLLM, friendly_error, gemini_available,
                 live_available)
from orchestrator import run_request
from policy import POLICY
from scenarios import SCENARIOS
from trace_fmt import fmt_event

st.set_page_config(page_title="CRM Ops Copilot", page_icon="🧭", layout="wide")

# --------------------------------------------------------------- access gate
# DEMO_PASSWORD set -> visitors must enter it. Unset locally -> no gate.
# On Render (RENDER=true) the app refuses to start without one, so the AI key can't be used by strangers.
DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "")
MAX_LIVE_RUNS_PER_HOUR = int(os.environ.get("MAX_LIVE_RUNS_PER_HOUR", "20"))
MAX_REQUEST_CHARS = 2000

if os.environ.get("RENDER") and not DEMO_PASSWORD:
    st.error("DEMO_PASSWORD is not set. Add it in the Render dashboard (Environment tab) and redeploy.")
    st.stop()
if DEMO_PASSWORD and not st.session_state.get("authed"):
    st.title("🧭 CRM Ops Copilot")
    st.caption("Multi-agent orchestration demo. Enter the demo password to continue.")
    with st.form("login"):
        entered = st.text_input("Demo password", type="password")
        ok = st.form_submit_button("Enter", type="primary")
    if ok:
        if hmac.compare_digest(entered.encode(), DEMO_PASSWORD.encode()):
            st.session_state["authed"] = True
            st.rerun()
        st.error("Wrong password.")
    st.stop()

try:
    crm = make_crm()
except CRMBackendError as e:  # e.g. CRM_BACKEND=zoho but Zoho settings missing or rejected
    st.error(f"Couldn't connect to the CRM: {e}")
    st.stop()

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("⚙️ Settings")
    BRAINS = {
        "Mock (instant, always works)": ("mock", True, None),
        f"Gemini ({GEMINI_MODEL})": ("gemini", gemini_available(), "GEMINI_API_KEY"),
        f"Claude ({MODEL})": ("claude", live_available(), "ANTHROPIC_API_KEY"),
    }
    mode = st.radio(
        "AI for the demo scenarios",
        list(BRAINS),
        index=0,
        help="Mock replays a scripted model: instant and reliable, ideal for the 6 built-in scenarios. "
             "Gemini and Claude are real AI (slower, and free tiers can be busy). Custom requests always use "
             "real AI. Orchestration, checks, approvals and the audit log are the same real code in every mode.",
    )
    scenario_brain, scenario_brain_ok, key_name = BRAINS[mode]
    if scenario_brain != "mock" and not scenario_brain_ok:
        st.warning(f"Set {key_name} in the environment before starting Streamlit to use this mode.")
    # Custom requests can't be scripted, so they always go to a real AI: Gemini first, else Claude.
    custom_brain = "gemini" if gemini_available() else ("claude" if live_available() else None)
    st.caption(f"CRM: **{crm.backend_label}**")
    reset_before = st.checkbox("Reset CRM before each run", value=True)
    if st.button("Reset CRM now", use_container_width=True):
        try:
            crm.reset()
        except CRMBackendError as e:
            st.error(f"Reset failed: {e}")
        else:
            st.session_state.pop("last", None)
            st.success("CRM reset to seed data.")

    st.divider()
    st.subheader("🧑‍⚖️ Human-approval rules")
    st.markdown(
        "\n".join(f"- {why}" for why in POLICY["always_approve"].values())
        + f"\n- Deals over **${POLICY['deal_amount_threshold']:,}**"
        + "\n- Closing a deal (won / lost)"
        + "\n- Moving the same deal more than once in one request"
        + f"\n- More than **{POLICY['max_auto_writes_per_run']}** changes in one request"
        + "\n- Any run where prompt injection was detected"
    )

# ------------------------------------------------------------------- header
st.title("🧭 CRM Ops Copilot")
st.caption(
    "1 orchestrator → 3 sub-agents (Contacts · Deals · Comms & Activity). Agents only **propose** actions. "
    "Each proposal passes: tool allowlist → prompt-injection guard → deterministic validators → approval policy → CRM."
)

pending = crm.approvals("pending")
PAGES = ["▶️ Run", "🧑‍⚖️ Approvals", "🗂️ CRM data", "📜 Audit log"]
nav = st.radio("View", PAGES, horizontal=True, key="nav", label_visibility="collapsed",
               format_func=lambda p: f"{p} ({len(pending)})" if p == PAGES[1] else p)
st.divider()

# ---------------------------------------------------------------------- run
if nav == PAGES[0]:
    options = [s["title"] for s in SCENARIOS] + ["✏️ Custom request (real AI)"]
    choice = st.selectbox("Demo scenario", options)
    sc = next((s for s in SCENARIOS if s["title"] == choice), None)
    if sc:
        st.info(f"**What this shows:** {sc['shows']}")
    request = st.text_area("Request", value=sc["request"] if sc else "", height=140, key=f"req_{choice}")

    if sc:
        brain, brain_ok = scenario_brain, scenario_brain_ok
    else:
        brain, brain_ok = custom_brain, custom_brain is not None
        if custom_brain:
            st.caption(f"Custom requests are handled by real AI ({custom_brain.title()}). "
                       "Free tiers can be busy; if so, try again in a minute.")
        else:
            st.caption("Custom requests need a real AI key (GEMINI_API_KEY). The 6 scenarios work in Mock mode.")
    live = brain not in ("mock", None)
    can_run = bool(request.strip()) and brain_ok
    if live:
        used = crm.live_runs_last_hour()
        if used >= MAX_LIVE_RUNS_PER_HOUR:
            can_run = False
            st.warning(f"Hourly limit of {MAX_LIVE_RUNS_PER_HOUR} AI runs reached. Use Mock mode or try again later.")
        else:
            st.caption(f"AI runs this hour: {used} / {MAX_LIVE_RUNS_PER_HOUR}")
        if len(request) > MAX_REQUEST_CHARS:
            can_run = False
            st.warning(f"Request is too long ({len(request)} characters, max {MAX_REQUEST_CHARS}).")
    if st.button("Run", type="primary", disabled=not can_run):
        with st.status("Orchestrating…", expanded=True) as status:
            failure = None
            try:
                if reset_before:
                    status.write("Resetting CRM to the demo data…")
                    crm.reset()
                if live:
                    crm.record_live_run(brain)
                if brain == "gemini":
                    llm = GeminiLLM(on_wait=lambda msg: status.write(f"⏳ {msg}"))
                elif brain == "claude":
                    llm = LiveLLM()
                else:
                    llm = MockLLM(crm, sc["script"], delay=0.35)
                ctx, summary = run_request(llm, crm, request, on_event=lambda e: status.write(fmt_event(e)))
            except CRMBackendError as e:  # the CRM itself failed (e.g. Zoho down or refused a write)
                failure = e
                status.update(label="The CRM didn't respond", state="error", expanded=False)
            except Exception as e:  # rate limit, busy model, bad key, network: explain it in plain words
                failure = e
                status.update(label="The AI provider didn't respond", state="error", expanded=False)
            else:
                status.update(label="Done", state="complete", expanded=False)
        if failure is not None:  # shown outside the collapsed status box so it can't be missed
            if isinstance(failure, CRMBackendError):
                st.warning(f"⚠️ {failure}")
            else:
                st.warning(f"⏳ {friendly_error(failure)}")
            if sc and not isinstance(failure, CRMBackendError):
                st.caption("Tip: choose **Mock** under *AI for the demo scenarios* in the sidebar: "
                           "same orchestration and safety checks, instant results.")
            with st.expander("Technical details"):
                st.code(f"{type(failure).__name__}: {failure}", language=None)
            st.stop()
        st.session_state["last"] = {"run_id": ctx.run_id, "summary": summary, "stats": ctx.stats, "tainted": ctx.tainted}
        st.rerun()

    last = st.session_state.get("last")
    if last:
        st.subheader(f"Result · run `{last['run_id']}`")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("✅ Applied", last["stats"]["applied"])
        c2.metric("⏸️ Waiting for human", last["stats"]["pending"])
        c3.metric("❌ Rejected / blocked", last["stats"]["rejected"])
        c4.metric("🛡️ Injection detected", "YES" if last["tainted"] else "no")
        st.markdown(last["summary"])
        if last["stats"]["pending"]:
            st.warning("Some actions are waiting for you in the **Approvals** tab.")
        with st.expander("Full trace", expanded=True):
            st.code("\n".join(fmt_event(e) for e in crm.audit(last["run_id"])), language=None)

# ---------------------------------------------------------------- approvals
if nav == PAGES[1]:
    if not pending:
        st.success("Nothing waiting for approval.")
    for a in pending:
        with st.container(border=True):
            st.markdown(f"### #{a['id']} · `{a['action']}` · by **{a['agent']}** agent · run `{a['run_id']}`")
            for r in a["reasons"]:
                st.markdown(f"- ⚠️ {r}")
            edited = st.text_area("Payload (you can edit before approving)",
                                  json.dumps(a["payload"], indent=2), height=170, key=f"p{a['id']}")
            note = st.text_input("Note (optional)", key=f"n{a['id']}")
            b1, b2, _ = st.columns([1, 1, 4])
            if b1.button("✅ Approve", key=f"a{a['id']}", type="primary"):
                try:
                    res = pipeline.approve(crm, a["id"], json.loads(edited), note)
                except json.JSONDecodeError as e:
                    res = {"status": "error", "errors": [f"Invalid JSON: {e}"]}
                if res["status"] == "applied":
                    st.toast(f"#{a['id']} applied")
                    st.rerun()
                else:
                    st.error("Re-check failed: " + "; ".join(res["errors"]))
            if b2.button("❌ Reject", key=f"r{a['id']}"):
                pipeline.reject(crm, a["id"], note)
                st.rerun()

    decided = [a for a in crm.approvals() if a["status"] != "pending"]
    if decided:
        st.subheader("History")
        st.dataframe(
            [{"id": a["id"], "action": a["action"], "agent": a["agent"], "status": a["status"],
              "note": a["decision_note"], "decided_at": a["decided_at"]} for a in decided],
            hide_index=True, use_container_width=True,
        )

# --------------------------------------------------------------------- data
if nav == PAGES[2]:
    if crm.backend_label.startswith("Zoho"):
        st.caption("Contacts and deals are read live from Zoho CRM (only the demo records this app created). "
                   "Notes and tasks are written to Zoho too; the list below is this app's copy.")
    t1, t2, t3, t4 = st.tabs(["Contacts", "Deals", "Notes & tasks", "Outbox (simulated)"])
    t1.dataframe(crm.table("contacts"), hide_index=True, use_container_width=True)
    t2.dataframe(crm.table("deals"), hide_index=True, use_container_width=True)
    t3.dataframe(crm.table("activities"), hide_index=True, use_container_width=True)
    t4.caption("Emails are never really sent. Approved emails land here.")
    t4.dataframe(crm.table("outbox"), hide_index=True, use_container_width=True)

# -------------------------------------------------------------------- audit
if nav == PAGES[3]:
    runs = crm.runs()
    if not runs:
        st.info("No runs yet.")
    else:
        labels = {
            r["run_id"]: f"{r['started']} · {r['run_id']} · {json.loads(r['request'] or '{}').get('request', '')[:70]}"
            for r in runs
        }
        rid = st.selectbox("Run", list(labels), format_func=labels.get)
        st.code("\n".join(fmt_event(e) for e in crm.audit(rid)), language=None)
        with st.expander("Raw events (JSON)"):
            st.json(crm.audit(rid))
