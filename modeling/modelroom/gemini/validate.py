"""Checks on everything Gemini returns before it is recorded (TEST, Moose 2026-11-30).

Gemini decides; this module only refuses what it is not allowed to say:
  - a candidate id we did not send, or a side that candidate does not have          -> evaluation dropped
  - a citation to a research item that does not exist                               -> citation dropped
  - a claim with a number that is in neither the candidate's own data nor the items it cites -> claim dropped
    (Gemini may not invent statistics, prices, probabilities or injuries)
  - a Recommend on a player the official / confirmed sources list as Out            -> turned into Pass, with the reason
  - "high" evidence quality while citing an item marked conflicting                 -> lowered to "medium"
  - a proposed probability outside 0.01-0.99                                        -> dropped
Every change is listed in the record's validator notes.
"""
from __future__ import annotations

import json
import re

NUM = re.compile(r"(?<![A-Za-z])[-+]?\d+(?:\.\d+)?")
SIDES = {"home", "away", "over", "under"}


def _numbers(x) -> set[float]:
    out: set[float] = set()
    for m in NUM.findall(json.dumps(x) if not isinstance(x, str) else x):
        try:
            out.add(round(abs(float(m)), 2))
        except ValueError:
            pass
    return out


WINDOW = re.compile(r"\b(?:last|past|previous|next)\s+(?:5|10|15)\b", re.I)


def _ok_numbers(text: str, allowed: set[float]) -> bool:
    text = WINDOW.sub("", text)                         # "his last 10" names the window our data uses
    for m in NUM.findall(text):
        v = round(abs(float(m)), 2)
        if v <= 10 and float(v).is_integer():
            continue                                   # small counts ("3 of his last 5", "2 starters") are allowed only if... see below
        if not any(abs(v - a) <= 0.051 or abs(v - round(a, 1)) < 1e-9 or abs(v * 100 - a * 100) < 0.6 or abs(v - a * 100) < 0.6 for a in allowed):
            return False
    return True


def _small_counts_ok(text: str, allowed: set[float]) -> bool:
    """Small whole numbers are tolerated only when the candidate data or cited items contain them, or they are 1-2."""
    for m in NUM.findall(WINDOW.sub("", text)):
        v = abs(float(m))
        if v <= 10 and v.is_integer() and v > 2 and not any(abs(v - a) < 1e-9 for a in allowed):
            return False
    return True


def clean_claims(claims, items: dict, cand_numbers: set[float], notes: list[str], where: str) -> list[dict]:
    out = []
    for c in claims or []:
        text = (c.get("text") or "").strip()
        if not text:
            continue
        cites = [x for x in (c.get("cites") or []) if x in items or x in ("model", "market", "stats")]
        dropped = [x for x in (c.get("cites") or []) if x not in cites]
        if dropped:
            notes.append(f"{where}: dropped unknown citation(s) {dropped[:3]}")
        allowed = set(cand_numbers)
        for x in cites:
            if x in items:
                allowed |= _numbers(items[x].get("text", "")) | _numbers(items[x].get("published") or "")
        if not (_ok_numbers(text, allowed) and _small_counts_ok(text, allowed)):
            notes.append(f"{where}: dropped a claim with a number not found in its sources")
            continue
        out.append({"text": text, "cites": cites})
    return out


def out_players(items: list[dict]) -> dict[str, dict]:
    """Players an official filing or a confirmed, current source lists as Out."""
    out = {}
    for it in items:
        if it.get("kind") == "injury" and it.get("injury_status") == "out" and it.get("status") == "confirmed" and it.get("player_id"):
            out[it["player_id"]] = it
    return out


def validate(raw: dict, cands: dict[str, dict], research: list[dict], players: dict | None = None) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    items = {it["id"]: it for it in research}
    outs = out_players(research)
    evals, seen = [], set()
    for e in (raw or {}).get("evaluations", []) or []:
        cid = e.get("candidate_id")
        c = cands.get(cid)
        if not c:
            notes.append(f"dropped an evaluation for an unknown candidate ({str(cid)[:40]})")
            continue
        if cid in seen:
            notes.append(f"{cid}: duplicate evaluation dropped")
            continue
        seen.add(cid)
        dec = e.get("decision") if e.get("decision") in ("recommend", "pass", "reject") else "pass"
        sel = e.get("selection")
        if sel not in c["sides"]:
            if dec == "recommend":
                notes.append(f"{cid}: recommend without a valid side -> pass")
            dec, sel = ("pass", None) if dec == "recommend" else (dec, None)
        # pass / reject keep the side Gemini considered (so a rejected side is on record)
        nums = _numbers({k: v for k, v in c.items() if k not in ("price_source",)}) | _numbers((players or {}).get(c.get("player_id")) or {})
        ev = {"candidate_id": cid, "decision": dec, "selection": sel,
              "evidence_quality": e.get("evidence_quality") if e.get("evidence_quality") in ("high", "medium", "low") else "low",
              "summary": (e.get("summary") or "").strip()[:500],
              "reason": (e.get("reason") or "").strip()[:300],
              "evidence_for": clean_claims(e.get("evidence_for"), items, nums, notes, cid),
              "evidence_against": clean_claims(e.get("evidence_against"), items, nums, notes, cid),
              "research_findings": clean_claims(e.get("research_findings"), items, nums, notes, cid),
              "risks": [str(r).strip()[:300] for r in (e.get("risks") or []) if str(r).strip()][:6],
              "model_missing": (e.get("model_missing") or "").strip()[:400],
              "disagrees_with_model": bool(e.get("disagrees_with_model")),
              "rank": e.get("rank") if isinstance(e.get("rank"), int) and dec == "recommend" else None}
        if not _ok_numbers(ev["summary"], nums | {n for x in ev["evidence_for"] + ev["evidence_against"] for i in x["cites"] if i in items for n in _numbers(items[i]["text"])}):
            notes.append(f"{cid}: summary had an unsupported number; replaced")
            ev["summary"] = ""
        if ev["reason"] and not _ok_numbers(ev["reason"], nums | {n for i in items for n in _numbers(items[i]["text"])}):
            notes.append(f"{cid}: reason had an unsupported number; replaced")
            ev["reason"] = ""
        adj = e.get("proposed_adjustment") or {}
        p, pj = adj.get("probability"), adj.get("projection")
        ev["proposed_adjustment"] = {"direction": adj.get("direction") if adj.get("direction") in ("higher", "lower", "none") else "none",
                                     "probability": p if isinstance(p, (int, float)) and 0.01 <= p <= 0.99 else None,
                                     "projection": pj if isinstance(pj, (int, float)) and pj >= 0 else None,
                                     "reason": (adj.get("reason") or "").strip()[:300], "validated": False}
        if dec == "recommend" and c["kind"] == "prop" and c.get("player_id") in outs:
            notes.append(f"{cid}: recommend on a player confirmed Out ({outs[c['player_id']]['id']}) -> pass")
            ev["decision"], ev["rank"] = "pass", None
        if ev["evidence_quality"] == "high" and any(items[i]["status"] == "conflicting" for x in ev["evidence_for"] + ev["evidence_against"] + ev["research_findings"] for i in x["cites"] if i in items):
            notes.append(f"{cid}: evidence quality high -> medium (cites conflicting sources)")
            ev["evidence_quality"] = "medium"
        if dec == "recommend" and not ev["evidence_for"]:
            notes.append(f"{cid}: recommend with no supported evidence -> pass")
            ev["decision"], ev["rank"] = "pass", None
        evals.append(ev)
    recs = sorted([e for e in evals if e["decision"] == "recommend"], key=lambda e: (e["rank"] or 999))
    for i, e in enumerate(recs, 1):
        e["rank"] = i
    return evals, notes
