"""Check which Gemini models your API key can use right now.

    $env:GEMINI_API_KEY = "..."      # set it yourself; never commit it
    python check_gemini.py

Sends one tiny tool-calling request to each candidate model and prints OK / the error.
Put the first OK model in GEMINI_MODEL (Render: Environment tab).
"""
from __future__ import annotations

import sys

from google import genai
from google.genai import errors, types

from llm import GEMINI_FALLBACKS, GEMINI_MODEL, gemini_available

EXTRA = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
         "gemini-3-flash-preview", "gemini-4-hydrogen", "gemini-2.5-flash-lite"]


def main() -> None:
    if not gemini_available():
        sys.exit("Set GEMINI_API_KEY in this terminal first.")
    client = genai.Client()
    candidates = list(dict.fromkeys([GEMINI_MODEL, *GEMINI_FALLBACKS, *EXTRA]))
    tool = types.Tool(function_declarations=[types.FunctionDeclaration(
        name="search_contacts", description="Search contacts.",
        parameters_json_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    )])
    config = types.GenerateContentConfig(
        system_instruction="You manage a CRM. Use tools.",
        tools=[tool],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
    )
    print(f"Configured: GEMINI_MODEL={GEMINI_MODEL}  backups={GEMINI_FALLBACKS}\n")
    for m in candidates:
        try:
            r = client.models.generate_content(model=m, contents="Find the contact Sarah Chen.", config=config)
            parts = r.candidates[0].content.parts if r.candidates and r.candidates[0].content else []
            called = any(p.function_call for p in parts or [])
            print(f"  OK    {m:<26} tool call: {'yes' if called else 'no (text reply)'}")
        except errors.APIError as e:
            print(f"  FAIL  {m:<26} {e.code} {str(getattr(e, 'message', e))[:90]}")


if __name__ == "__main__":
    main()
