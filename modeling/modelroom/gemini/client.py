"""Gemini from the TEST refresh (GitHub Actions), server side only (Moose 2026-11-30).

- Key: the GEMINI_API_KEY environment variable (an Actions secret). Sent only in the x-goog-api-key header; never
  printed, logged, stored or returned. Nothing here runs in production (the refresh that calls it is TEST only).
- Free tier only. Billing is never touched. A 429 means the free quota (or a feature the free tier does not include)
  was refused: the caller records "unavailable" and moves on; nothing is retried in a loop.
- Time budget (2026-12-18): MODELROOM_GEMINI_DEADLINE (Unix time, set by the refresh) is a hard stop. No request starts
  with less than MIN_REQUEST_S left, every request (connect, wait and the whole response; each socket read waits only
  for the time actually left, and a hard guard returns at the limit whatever the network does) ends by the deadline, and a refused request says "budget". Each request is logged on one line (model, outcome,
  seconds, time left): never the key, the prompt or the answer.
- Google Search grounding: verified 2026-11-30 that our free-tier key is refused (HTTP 429 on gemini-3.5-flash-lite and
  gemini-3.8-flash, generateContent and Interactions). It is wired in but OFF. It can only be switched on by setting
  MODELROOM_GEMINI_SEARCH=on after Moose enables billing himself, and then at most MODELROOM_GEMINI_SEARCH_MAX grounded
  requests per run (default 2) are made. With it off, Gemini sees only the sources this pipeline fetched itself.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.8-flash"            # decisions: the strongest Flash model the free key lists
FALLBACK_MODEL = "gemini-3.5-flash-lite"      # the site's current model; used when the first is refused
TIMEOUT = 120                                 # one request, at most (less when the deadline is nearer)
MIN_REQUEST_S = 20                            # do not start a request with less time than this left


def deadline() -> float | None:
    """The refresh's hard stop for Gemini work (Unix time), or None when there is none (local runs, tests)."""
    v = os.environ.get("MODELROOM_GEMINI_DEADLINE", "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def remaining() -> float | None:
    d = deadline()
    return None if d is None else d - time.time()


def log(msg: str) -> None:
    """Progress line for the Actions log (stderr, flushed). Callers pass counts, ids and timings only."""
    import sys
    left = remaining()
    print(f"gemini: {msg}" + ("" if left is None else f" [{max(0, int(left))}s left]"), file=sys.stderr, flush=True)


@dataclass
class Outcome:
    ok: bool
    model: str
    json: object = None
    reason: str = ""             # disabled | quota | error | timeout | blocked | format | budget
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


def _sock(r):
    """The socket under an http.client response (plain or TLS), or None for anything else (test doubles)."""
    return getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)


def _read_by(r, until: float) -> bytes:
    """The whole response body, or TimeoutError once `until` passes (2026-12-18).

    Every read waits at most for the time actually left: the socket's timeout is set to it before each read, and each
    read is a single receive (read1), so a response that stalls cannot block past the limit, however it trickles."""
    parts = []
    sock = _sock(r)
    read = getattr(r, "read1", None) or r.read
    while True:
        left = until - time.time()
        if left <= 0:
            raise TimeoutError("response not complete before the request's time limit")
        if getattr(r, "isclosed", lambda: False)():
            return b"".join(parts)                     # the whole body has been read and the connection closed
        if sock is not None:
            try:
                sock.settimeout(max(0.05, left))
            except OSError:                            # closed underneath: the next read returns what is left, or b""
                sock = None
        chunk = read(65536)
        if not chunk:
            return b"".join(parts)
        parts.append(chunk)


def _post_once(model: str, body: dict, limit: float) -> tuple[int, dict]:
    key = os.environ["GEMINI_API_KEY"].strip()
    req = urllib.request.Request(f"{BASE}/models/{model}:generateContent", data=json.dumps(body).encode(),
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"}, method="POST")
    until = time.time() + limit
    try:
        with urllib.request.urlopen(req, timeout=max(0.05, limit)) as r:
            return r.status, json.loads(_read_by(r, until))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("error", {}).get("status", "")
        except Exception:  # noqa: BLE001
            msg = ""
        return e.code, {"_status": msg}


def _post(model: str, body: dict, limit: float = TIMEOUT) -> tuple[int, dict]:
    """One request that returns (or raises TimeoutError) within `limit` seconds, whatever the network does.

    The per-read limit above bounds the body; this hard guard also bounds the connection and the wait for the response
    headers. A request still running at the limit is abandoned (its daemon thread ends at its own socket timeout, at
    most `limit` later, and its answer is never used)."""
    import threading
    box: dict = {}

    def work():
        try:
            box["ok"] = _post_once(model, body, limit)
        except BaseException as e:  # noqa: BLE001 - handed to the caller below
            box["err"] = e
    t = threading.Thread(target=work, daemon=True, name=f"gemini-{model}")
    t.start()
    t.join(max(0.05, limit) + 0.25)
    if t.is_alive():
        raise TimeoutError(f"request not complete within {limit:.0f}s")
    if "err" in box:
        raise box["err"]
    return box["ok"]


def generate_json(system: str, user: str, schema: dict, max_tokens: int = 8000, grounded: bool = False,
                  temperature: float = 0.2, post=_post) -> Outcome:
    """One structured request; the first listed model, then the fallback if the first is refused (429 / 404 / 5xx)."""
    if not enabled():
        return Outcome(False, "", reason="disabled")
    use_search = grounded and search_enabled()
    last = Outcome(False, "", reason="error")
    for model in models():
        left = remaining()
        if left is not None and left < MIN_REQUEST_S:
            log(f"request {model}: not started (budget)")
            return Outcome(False, model, reason="budget")
        limit = TIMEOUT if left is None else min(TIMEOUT, left - 5)
        cfg = {"temperature": temperature, "maxOutputTokens": max_tokens, "responseMimeType": "application/json", "responseSchema": schema}
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": cfg}
        if use_search:
            body["tools"] = [{"google_search": {}}]
            cfg.pop("responseSchema")                     # schema + tools is not accepted on every model: ask for JSON in the prompt
        t0 = time.time()
        try:
            st, d = post(model, body) if post is not _post else post(model, body, limit)
        except (TimeoutError, OSError):
            last = Outcome(False, model, reason="timeout", latency_s=round(time.time() - t0, 1))
            log(f"request {model}: timeout after {last.latency_s}s")
            continue
        except (http.client.HTTPException, ValueError) as e:
            # 2026-12-18: a response cut off or garbled on the way (IncompleteRead, a body that is not JSON, a broken
            # status line...) is an ordinary failed request, like a 5xx: the next model is tried, then the caller's
            # single retry. It used to escape and stop the whole league's decisions run.
            last = Outcome(False, model, reason="error", latency_s=round(time.time() - t0, 1))
            log(f"request {model}: incomplete or unreadable response ({type(e).__name__}) after {last.latency_s}s")
            continue
        lat = round(time.time() - t0, 1)
        if st == 429:
            last = Outcome(False, model, reason="quota", latency_s=lat)
            log(f"request {model}: quota (429) in {lat}s")
            continue
        if st in (404, 500, 502, 503, 504):
            last = Outcome(False, model, reason="error", latency_s=lat)
            log(f"request {model}: HTTP {st} in {lat}s")
            continue
        if st != 200:
            log(f"request {model}: HTTP {st} in {lat}s")
            return Outcome(False, model, reason="error", latency_s=lat)
        if (d.get("promptFeedback") or {}).get("blockReason"):
            log(f"request {model}: blocked in {lat}s")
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
            log(f"request {model}: unreadable answer in {lat}s")
            return Outcome(False, model, reason="format", usage=usage, grounding=grounding, latency_s=lat)
        log(f"request {model}: ok in {lat}s ({usage['output']} output tokens)")
        return Outcome(True, model, json=parsed, usage=usage, grounding=grounding, latency_s=lat)
    return last


def _strip_fence(t: str) -> str:
    t = t.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    return t
