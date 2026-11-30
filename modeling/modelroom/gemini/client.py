"""Gemini from the TEST refresh (GitHub Actions), server side only (Moose 2026-11-30).

- Key: the GEMINI_API_KEY environment variable (an Actions secret). Sent only in the x-goog-api-key header; never
  printed, logged, stored or returned. Nothing here runs in production (the refresh that calls it is TEST only).
- Free tier only. Billing is never touched. A 429 means the free quota (or a feature the free tier does not include)
  was refused: the caller records "unavailable" and moves on; nothing is retried in a loop.
- Google Search grounding: verified 2026-11-30 that our free-tier key is refused (HTTP 429 on gemini-3.5-flash-lite and
  gemini-3.8-flash, generateContent and Interactions). It is wired in but OFF. It can only be switched on by setting
  MODELROOM_GEMINI_SEARCH=on after Moose enables billing himself, and then at most MODELROOM_GEMINI_SEARCH_MAX grounded
  requests per run (default 2) are made. With it off, Gemini sees only the sources this pipeline fetched itself.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.8-flash"            # decisions: the strongest Flash model the free key lists
FALLBACK_MODEL = "gemini-3.5-flash-lite"      # the site's current model; used when the first is refused
TIMEOUT = 120


@dataclass
class Outcome:
    ok: bool
    model: str
    json: object = None
    reason: str = ""             # disabled | quota | error | timeout | blocked | format
    usage: dict = field(default_factory=dict)
    grounding: dict | None = None
    latency_s: float = 0.0


def enabled() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip()) and os.environ.get("MODELROOM_GEMINI", "on") != "off"


def search_enabled() -> bool:
    return os.environ.get("MODELROOM_GEMINI_SEARCH", "off") == "on"


def search_budget() -> int:
    v = os.environ.get("MODELROOM_GEMINI_SEARCH_MAX", "2")
    return int(v) if v.isdigit() else 2


MIDDLE_MODEL = "gemini-3.5-flash"            # 2026-11-30: 3.8 Flash answered 429 on the free key; try 3.5 Flash next


def models() -> list[str]:
    first = os.environ.get("MODELROOM_GEMINI_DECISION_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return list(dict.fromkeys([first, MIDDLE_MODEL, FALLBACK_MODEL]))


def _post(model: str, body: dict) -> tuple[int, dict]:
    key = os.environ["GEMINI_API_KEY"].strip()
    req = urllib.request.Request(f"{BASE}/models/{model}:generateContent", data=json.dumps(body).encode(),
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("error", {}).get("status", "")
        except Exception:  # noqa: BLE001
            msg = ""
        return e.code, {"_status": msg}


def generate_json(system: str, user: str, schema: dict, max_tokens: int = 8000, grounded: bool = False,
                  temperature: float = 0.2, post=_post) -> Outcome:
    """One structured request; the first listed model, then the fallback if the first is refused (429 / 404 / 5xx)."""
    if not enabled():
        return Outcome(False, "", reason="disabled")
    use_search = grounded and search_enabled()
    last = Outcome(False, "", reason="error")
    for model in models():
        cfg = {"temperature": temperature, "maxOutputTokens": max_tokens, "responseMimeType": "application/json", "responseSchema": schema}
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": cfg}
        if use_search:
            body["tools"] = [{"google_search": {}}]
            cfg.pop("responseSchema")                     # schema + tools is not accepted on every model: ask for JSON in the prompt
        t0 = time.time()
        try:
            st, d = post(model, body)
        except (TimeoutError, OSError):
            last = Outcome(False, model, reason="timeout", latency_s=round(time.time() - t0, 1))
            continue
        lat = round(time.time() - t0, 1)
        if st == 429:
            last = Outcome(False, model, reason="quota", latency_s=lat)
            continue
        if st in (404, 500, 502, 503, 504):
            last = Outcome(False, model, reason="error", latency_s=lat)
            continue
        if st != 200:
            return Outcome(False, model, reason="error", latency_s=lat)
        if (d.get("promptFeedback") or {}).get("blockReason"):
            return Outcome(False, model, reason="blocked", latency_s=lat)
        c = (d.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", []))
        u = d.get("usageMetadata") or {}
        usage = {"prompt": u.get("promptTokenCount", 0), "output": u.get("candidatesTokenCount", 0), "thinking": u.get("thoughtsTokenCount", 0)}
        gm = c.get("groundingMetadata") or None
        grounding = None
        if gm:
            grounding = {"queries": gm.get("webSearchQueries") or [],
                         "sources": [{"title": (ch.get("web") or {}).get("title"), "url": (ch.get("web") or {}).get("uri")} for ch in gm.get("groundingChunks") or []]}
        try:
            parsed = json.loads(_strip_fence(text))
        except ValueError:
            return Outcome(False, model, reason="format", usage=usage, grounding=grounding, latency_s=lat)
        return Outcome(True, model, json=parsed, usage=usage, grounding=grounding, latency_s=lat)
    return last


def _strip_fence(t: str) -> str:
    t = t.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    return t
