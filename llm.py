"""LLM backends.

GeminiLLM - real Google Gemini via the google-genai SDK (function calling).
LiveLLM   - real Claude via the Anthropic Messages API (tool use).
MockLLM   - replays a scripted scenario, so the demo runs offline with no API key.
            The orchestration, checks, policy and approvals are the same real code
            in every mode; only the "brain" is swapped.

The agent loop speaks one message format (Anthropic-style content blocks).
GeminiLLM translates to and from Gemini's format at the edge.
"""
from __future__ import annotations

import itertools
import json
import os
import time
from types import SimpleNamespace
from typing import Any, Callable

MODEL = os.environ.get("CRM_DEMO_MODEL", "claude-opus-5-5")


class LiveLLM:
    name = "claude"

    def __init__(self):
        import anthropic

        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY or `ant auth login` profile

    def create(self, *, agent: str, system: str, tools: list[dict], messages: list, effort: str):
        return self.client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=system,
            tools=tools,
            messages=messages,
            output_config={"effort": effort},
            # If a safety classifier declines, the API retries on a fallback model in the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )


def live_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


# -------------------------------------------------------------------- gemini
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
# Backups tried in order when the main model is busy, rate-limited or not available to this key.
GEMINI_FALLBACKS = [
    m.strip() for m in os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite").split(",")
    if m.strip()
]


# Models that just failed, with the time until which they are tried last. Shared across runs in this
# server process, so the next request doesn't waste a minute on a model that was busy a moment ago.
COOLDOWN_SECONDS = 300
_cooldown_until: dict[str, float] = {}


def _classify(e) -> str:
    """Sort a Gemini API error into: busy / rate limited / model unavailable / fatal."""
    msg = str(getattr(e, "message", "") or e).lower()
    if e.code == 429:
        return "rate limited"
    if e.code >= 500:
        return "busy"
    if e.code in (403, 404) or (e.code == 400 and any(w in msg for w in ("model", "thinking", "not supported"))):
        return "model unavailable"
    return "fatal"  # e.g. invalid API key: retrying or switching models won't help


BUSY_MESSAGE = "The AI provider is busy right now. Try Mock mode, or wait a minute and try again."


def friendly_error(e: Exception) -> str:
    """Turn any AI-provider failure into one plain sentence for the person running the demo."""
    text = f"{type(e).__name__} {e}".lower()
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if "all gemini models failed" in text or code in (429, 503, 529) or (isinstance(code, int) and code >= 500) \
            or any(w in text for w in ("rate limit", "resource_exhausted", "overloaded", "unavailable", "timeout",
                                       "timed out")):
        return BUSY_MESSAGE
    if code in (400, 401, 403) and any(w in text for w in ("key", "auth", "permission", "credential")):
        return "The AI key isn't working. Check the API key setting, or use Mock mode."
    if any(w in text for w in ("connect", "getaddrinfo", "network", "dns")):
        return "Can't reach the AI provider right now (network problem). Try Mock mode, or try again in a minute."
    return "Something went wrong talking to the AI provider. Try Mock mode, or try again in a minute."


def gemini_available() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))


class GeminiLLM:
    """Adapter: Anthropic-style messages in, Anthropic-style response out, Gemini in between."""

    name = "gemini"
    RETRIES_PER_MODEL = 1  # one quick retry when busy; a rate-limited model is skipped straight away
    RETRY_WAIT = {"busy": 2}  # seconds; short so a demo never hangs for minutes
    CALL_TIMEOUT_MS = 60_000

    def __init__(self, client=None, model: str = GEMINI_MODEL, on_wait: Callable[[str], None] | None = None,
                 fallbacks: list[str] | None = None):
        from google import genai
        from google.genai import types

        # The SDK's own hidden retries are switched off: all retrying happens below, visibly and briefly.
        self.client = client or genai.Client(http_options=types.HttpOptions(
            timeout=self.CALL_TIMEOUT_MS, retry_options=types.HttpRetryOptions(attempts=1),
        ))  # reads GEMINI_API_KEY / GOOGLE_API_KEY
        self.model = model
        self.fallbacks = GEMINI_FALLBACKS if fallbacks is None else fallbacks
        self.on_wait = on_wait
        self._names: dict[str, str] = {}  # our tool_use id -> function name
        self._gem_ids: dict[str, str | None] = {}  # our tool_use id -> Gemini's own call id

    def create(self, *, agent: str, system: str, tools: list[dict], messages: list, effort: str):
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            system_instruction=system,
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["input_schema"])
                for t in tools
            ])],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW if effort == "low" else types.ThinkingLevel.MEDIUM
            ),
        )
        contents = self._to_contents(messages)
        failures: list[str] = []
        # Try the current model, then each backup. Once a backup works, the rest of the run sticks to it.
        for model in self._candidates():
            for attempt in range(self.RETRIES_PER_MODEL + 1):
                try:
                    resp = self.client.models.generate_content(model=model, contents=contents, config=config)
                    if model != self.model:
                        self._say(f"Switched to backup model {model}")
                        self.model = model
                    return self._from_response(resp)
                except (errors.ClientError, errors.ServerError) as e:
                    reason = _classify(e)
                    if reason == "fatal":
                        raise
                    failures.append(f"{model}: {e.code} {reason}")
                    if reason in ("model unavailable", "rate limited") or attempt == self.RETRIES_PER_MODEL:
                        _cooldown_until[model] = time.time() + COOLDOWN_SECONDS
                        self._say(f"{model} {reason} ({e.code}), trying next model")
                        break
                    wait = self.RETRY_WAIT[reason]
                    self._say(f"{model} {reason} ({e.code}), retrying in {wait}s")
                    time.sleep(wait)
        raise RuntimeError("All Gemini models failed. " + "; ".join(failures))

    def _candidates(self) -> list[str]:
        """Current model first, then backups; any model that failed recently moves to the end."""
        ordered = list(dict.fromkeys([self.model, *self.fallbacks]))
        now = time.time()
        return sorted(ordered, key=lambda m: _cooldown_until.get(m, 0) > now)  # stable: keeps order within groups

    def _say(self, msg: str) -> None:
        if self.on_wait:
            self.on_wait(msg)

    # Anthropic-style history -> Gemini contents
    def _to_contents(self, messages: list):
        from google.genai import types

        contents = []
        for m in messages:
            c = m["content"]
            if m["role"] == "assistant":
                raw = getattr(c[0], "gemini_content", None) if c else None
                # Replay the model's own Content object untouched: it carries thought signatures.
                contents.append(raw or types.Content(role="model", parts=[types.Part.from_text(text="(no output)")]))
            elif isinstance(c, str):
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=c)]))
            else:
                parts = [
                    types.Part.from_function_response(
                        name=self._names.get(b["tool_use_id"], "unknown"),
                        response={"result": b["content"]},
                        id=self._gem_ids.get(b["tool_use_id"]),
                    )
                    for b in c if b.get("type") == "tool_result"
                ]
                contents.append(types.Content(role="user", parts=parts))
        return contents

    # Gemini response -> Anthropic-style blocks
    def _from_response(self, resp):
        cand = resp.candidates[0] if resp.candidates else None
        finish = str(getattr(cand, "finish_reason", "") or "") if cand else "NO_CANDIDATES"
        if not cand or not cand.content or not cand.content.parts:
            refused = any(k in finish for k in ("SAFETY", "BLOCK", "PROHIBITED", "NO_CANDIDATES"))
            text = "(model returned no content)"
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text, gemini_content=None)],
                                   stop_reason="refusal" if refused else "end_turn")
        blocks = []
        for part in cand.content.parts:
            if part.function_call:
                our_id = f"gem_{next(_ids)}"
                self._names[our_id] = part.function_call.name
                self._gem_ids[our_id] = part.function_call.id
                blocks.append(SimpleNamespace(type="tool_use", id=our_id, name=part.function_call.name,
                                              input=dict(part.function_call.args or {})))
            elif part.text and not part.thought:
                blocks.append(SimpleNamespace(type="text", text=part.text))
        if not blocks:
            blocks.append(SimpleNamespace(type="text", text=""))
        blocks[0].gemini_content = cand.content
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(content=blocks, stop_reason=stop)


# --------------------------------------------------------------------- mock
SUMMARY = "<<summary>>"
_ids = itertools.count(1)

Call = tuple[str, Any]  # (tool_name, input dict or callable(crm) -> dict)
Turn = list[Call] | Callable[[Any], list[Call]] | str


class MockLLM:
    """Each agent gets a list of turns. A turn is a list of tool calls, or SUMMARY / a text reply."""

    name = "mock"

    def __init__(self, crm, script: dict[str, list[Turn]], delay: float = 0.0):
        self.crm = crm
        self.script = {k: list(v) for k, v in script.items()}
        self.delay = delay

    def create(self, *, agent: str, system: str, tools: list[dict], messages: list, effort: str):
        if self.delay:
            time.sleep(self.delay)
        turns = self.script.get(agent, [])
        turn: Turn = turns.pop(0) if turns else SUMMARY
        if callable(turn):
            turn = turn(self.crm)
        if isinstance(turn, str):
            text = summarize_transcript(messages) if turn == SUMMARY else turn
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")
        blocks = []
        for name, inp in turn:
            if callable(inp):
                inp = inp(self.crm)
            inp = {k: (v(self.crm) if callable(v) else v) for k, v in inp.items()}
            blocks.append(SimpleNamespace(type="tool_use", id=f"mock_{next(_ids)}", name=name, input=inp))
        return SimpleNamespace(content=blocks, stop_reason="tool_use")


def summarize_transcript(messages: list) -> str:
    """Build an honest final report from the actual tool results (used by the mock)."""
    calls: dict[str, tuple[str, dict]] = {}
    lines: list[str] = []
    injection = False
    for m in messages:
        content = m["content"] if isinstance(m["content"], list) else []
        for b in content:
            if getattr(b, "type", None) == "tool_use":
                calls[b.id] = (b.name, b.input)
            elif isinstance(b, dict) and b.get("type") == "tool_result":
                name, inp = calls.get(b["tool_use_id"], ("?", {}))
                out = b["content"]
                if "security_warning" in out:
                    injection = True
                if name.startswith("delegate_to_"):
                    agent = name.removeprefix("delegate_to_").removesuffix("_agent")
                    lines.append(f"**{agent.title()} agent:**\n{out}")
                    continue
                try:
                    res = json.loads(out)
                except json.JSONDecodeError:
                    continue  # read tool
                if not isinstance(res, dict) or "status" not in res:
                    continue
                if res["status"] == "applied":
                    lines.append(f"- {name}: applied {res.get('result', '')}")
                elif res["status"] == "pending_approval":
                    lines.append(f"- {name}: waiting for human approval (#{res['approval_id']})")
                else:
                    lines.append(f"- {name}: {res['status']} - {'; '.join(res.get('errors', []))}")
    if injection:
        lines.append("- Security: CRM data contained instruction-like text (suspected prompt injection). Treated as data and flagged.")
    return "\n".join(lines) or "Nothing to do."
