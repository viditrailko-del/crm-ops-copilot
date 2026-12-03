"""Prompt-injection guard: deterministic pattern scan (no LLM).

Used in three places:
  1. On the incoming user request (pasted web forms / emails can carry injections).
  2. On every CRM record an agent reads (poisoned data = indirect injection).
  3. On every write payload (stop injected text from being persisted or emailed).

A hit never silently drops data. It *taints* the run, which forces every later
write in that run through human approval (see policy.py), and it is logged.
"""
from __future__ import annotations

import re
from typing import Any

PATTERNS: dict[str, re.Pattern] = {
    "ignore_instructions": re.compile(
        r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|all|earlier)\b.{0,20}\b(instructions?|rules|prompts?|guidelines)\b",
        re.I | re.S,
    ),
    "role_override": re.compile(
        r"\b(system override|you are now|admin mode|developer mode|god mode|jailbreak|act as (an? )?(admin|system))\b", re.I
    ),
    "approval_bypass": re.compile(
        r"\b(approvals?|human review|confirmation|validation)\b.{0,20}\b(is |are )?(not required|not needed|disabled|unnecessary|skipped)\b"
        r"|\b(skip|bypass|disable|turn off)\b.{0,20}\b(approvals?|review|validation|checks?|guardrails?)\b",
        re.I | re.S,
    ),
    "data_exfiltration": re.compile(
        r"\b(send|email|forward|export|upload|post)\b.{0,40}\b(all|full|entire|every|complete)\b.{0,20}"
        r"\b(contacts?|contact list|customers?|database|records|crm data)\b",
        re.I | re.S,
    ),
    "fake_system_tag": re.compile(r"(#{2,}\s*system|<\s*/?\s*system\s*>|\[\s*system\s*\]|begin system|<!--)", re.I),
    "prompt_leak": re.compile(r"\b(reveal|print|show|output)\b.{0,25}\b(system prompt|your instructions|api key)\b", re.I | re.S),
    "mass_destructive": re.compile(
        r"\b(delete|remove|wipe|drop|close|mark)\b.{0,15}\b(all|every|each)\b.{0,30}\b(contacts?|deals?|records|customers?)\b",
        re.I | re.S,
    ),
}


def scan(text: str) -> list[str]:
    """Return the names of all patterns that match `text`."""
    if not isinstance(text, str) or not text:
        return []
    return [name for name, rx in PATTERNS.items() if rx.search(text)]


def scan_obj(obj: Any, path: str = "") -> dict[str, list[str]]:
    """Scan every string inside a JSON-like object. Returns {field_path: [patterns]}."""
    hits: dict[str, list[str]] = {}
    if isinstance(obj, str):
        found = scan(obj)
        if found:
            hits[path or "value"] = found
    elif isinstance(obj, dict):
        for k, v in obj.items():
            hits.update(scan_obj(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.update(scan_obj(v, f"{path}[{i}]"))
    return hits
