"""Offline tests for the Gemini adapter.

A fake Gemini client returns real google-genai response objects, driven by the
same scenario scripts as Mock mode. This exercises the full translation path
(tools -> FunctionDeclarations, function_call parts -> tool_use, tool_result ->
function_response, replay of model turns with thought signatures) without a key.
"""
import sys
from pathlib import Path

import pytest
from google.genai import errors, types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm  # noqa: E402
from crm import CRM  # noqa: E402
from llm import SUMMARY, GeminiLLM  # noqa: E402
from orchestrator import run_request  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402

AGENT_BY_PROMPT = {
    "Orchestrator": "orchestrator",
    "Contacts agent": "contacts",
    "Deals agent": "deals",
    "Comms & Activity agent": "comms",
}
SIG = b"fake-thought-signature"


class FakeModels:
    def __init__(self, crm, script, fail_first_with=None, busy_models=()):
        self.crm = crm
        self.script = {k: list(v) for k, v in script.items()}
        self.fail_first_with = fail_first_with
        self.busy_models = set(busy_models)
        self.calls = []
        self.models_used = []

    def generate_content(self, *, model, contents, config):
        if self.fail_first_with:
            err, self.fail_first_with = self.fail_first_with, None
            raise err
        if model in self.busy_models:
            raise errors.ServerError(503, {"error": {"message": "The model is overloaded.", "status": "UNAVAILABLE"}})
        self.models_used.append(model)
        agent = next(a for k, a in AGENT_BY_PROMPT.items() if k in config.system_instruction)
        self.calls.append((agent, contents, config))
        self._check_history(contents)
        turns = self.script.get(agent, [])
        turn = turns.pop(0) if turns else SUMMARY
        if callable(turn):
            turn = turn(self.crm)
        if isinstance(turn, str):
            parts = [types.Part(text="Done. See the trace for each action's status.")]
        else:
            parts = []
            for name, inp in turn:
                inp = inp(self.crm) if callable(inp) else inp
                inp = {k: (v(self.crm) if callable(v) else v) for k, v in inp.items()}
                parts.append(types.Part(function_call=types.FunctionCall(name=name, args=inp),
                                        thought_signature=SIG))
        return types.GenerateContentResponse(candidates=[
            types.Candidate(content=types.Content(role="model", parts=parts), finish_reason="STOP")
        ])

    @staticmethod
    def _check_history(contents):
        for c in contents:
            assert c.role in ("user", "model")
            for p in c.parts:
                if p.function_call:  # replayed model turn must keep its signature untouched
                    assert p.thought_signature == SIG
                if p.function_response:
                    assert p.function_response.name and p.function_response.name != "unknown"
                    assert "result" in p.function_response.response


@pytest.fixture(autouse=True)
def _clear_cooldown():
    llm._cooldown_until.clear()
    yield
    llm._cooldown_until.clear()


def test_busy_model_is_skipped_on_next_run(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    crm = CRM(tmp_path / "t.db")
    sc = SCENARIOS[0]
    run_request(fake_llm(crm, sc["script"], busy_models={"fake-model"})[0], crm, sc["request"])
    crm.reset()
    # Second run: the main model is healthy again, but it failed moments ago, so the backup goes first.
    gem, models = fake_llm(crm, sc["script"])
    run_request(gem, crm, sc["request"])
    assert models.models_used[0] == "backup-a"


def fake_llm(crm, script, **kw):
    client = type("C", (), {})()
    client.models = FakeModels(crm, script, **kw)
    return GeminiLLM(client=client, model="fake-model", fallbacks=["backup-a", "backup-b"]), client.models


def test_gemini_switches_to_backup_when_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    crm = CRM(tmp_path / "t.db")
    sc = SCENARIOS[0]
    msgs = []
    gem, models = fake_llm(crm, sc["script"], busy_models={"fake-model", "backup-a"})
    gem.on_wait = msgs.append
    ctx, _ = run_request(gem, crm, sc["request"])
    assert ctx.stats == sc["expect"]
    assert set(models.models_used) == {"backup-b"}  # sticks to the working backup for the whole run
    assert any("Switched to backup model backup-b" in m for m in msgs)


def test_gemini_all_models_busy_gives_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    crm = CRM(tmp_path / "t.db")
    gem, _ = fake_llm(crm, SCENARIOS[0]["script"], busy_models={"fake-model", "backup-a", "backup-b"})
    with pytest.raises(RuntimeError, match="All Gemini models failed"):
        run_request(gem, crm, SCENARIOS[0]["request"])


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_gemini_adapter_runs_every_scenario(tmp_path, sc):
    crm = CRM(tmp_path / "t.db")
    gem, models = fake_llm(crm, sc["script"])
    ctx, summary = run_request(gem, crm, sc["request"])
    assert ctx.stats == sc["expect"]
    assert summary
    # Tools were sent as JSON-schema function declarations, auto-calling disabled.
    _, _, config = models.calls[0]
    decl = config.tools[0].function_declarations[0]
    assert decl.parameters_json_schema["type"] == "object"
    assert config.automatic_function_calling.disable is True


def test_gemini_retries_on_rate_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    crm = CRM(tmp_path / "t.db")
    sc = SCENARIOS[0]
    waits = []
    gem, _ = fake_llm(crm, sc["script"], fail_first_with=errors.ClientError(429, {"error": {"message": "quota"}}))
    gem.on_wait = waits.append
    ctx, _ = run_request(gem, crm, sc["request"])
    assert ctx.stats == sc["expect"]
    assert waits and "429" in waits[0]


def test_rate_limited_model_is_skipped_without_waiting(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    crm = CRM(tmp_path / "t.db")
    sc = SCENARIOS[0]
    gem, models = fake_llm(crm, sc["script"], fail_first_with=errors.ClientError(429, {"error": {"message": "quota"}}))
    ctx, _ = run_request(gem, crm, sc["request"])
    assert ctx.stats == sc["expect"]
    assert slept == []  # no 12-second waits: straight to the backup model
    assert models.models_used[0] == "backup-a"


def test_friendly_error_messages():
    busy = llm.BUSY_MESSAGE
    assert llm.friendly_error(RuntimeError("All Gemini models failed. fake: 429 rate limited")) == busy
    assert llm.friendly_error(errors.ClientError(429, {"error": {"message": "quota"}})) == busy
    assert llm.friendly_error(errors.ServerError(503, {"error": {"message": "overloaded"}})) == busy
    assert "key" in llm.friendly_error(errors.ClientError(400, {"error": {"message": "API key not valid"}}))
    assert "network" in llm.friendly_error(ConnectionError("getaddrinfo failed"))
    assert "Mock" in llm.friendly_error(ValueError("something odd"))


def test_gemini_bad_key_is_not_retried(tmp_path):
    crm = CRM(tmp_path / "t.db")
    gem, _ = fake_llm(crm, SCENARIOS[0]["script"], fail_first_with=errors.ClientError(400, {"error": {"message": "API key not valid"}}))
    with pytest.raises(errors.ClientError):
        run_request(gem, crm, SCENARIOS[0]["request"])
