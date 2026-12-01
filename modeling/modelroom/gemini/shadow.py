"""Shadow tests of the AI decision engine (TEST, approved by Moose 2026-11-30). Never shown on the site, never replace
the live decision. Each shadow runs on the SAME game, at the SAME moment, with the SAME model numbers and research as a
live decision; each differs from live in exactly one way:

  A  no anchoring       the model's preferred side is hidden from the AI (all projections, probabilities for both
                        sides, distributions and statistics are still given); agreement with the model is measured after
  B  evidence quality   every claim is tagged with an evidence category (model projection and recent form are ONE
                        category); a recommendation needs three different categories and an explicit strongest
                        argument against it ("none credible" allowed, never invented); "high" needs independent research
                        the model does not already use. Checked by code, not just asked for.
  C  median thresholds  model-only player props use the whole-number threshold nearest the model's median instead of
                        the coarse published list (priced bets and game lines unchanged); the live threshold system stays

Records: private R2 v1/gemini/shadow/<A|B|C>/<league>/games/<date>/<game>/run-<ts>.json; public ledger
preview-ledger/gemini_shadow_decisions_day_*.jsonl (same commitment format as live, version shadow-<X>-1). Budget:
shadows run only after live, only for games starting within SHADOW_WINDOW_H, at most SHADOW_DAILY_CAP requests a
Pacific day and never past TOTAL_DAILY_CAP together with live; a refused request (free quota) stops the shadows.
Nothing here forces a disagreement, an Under or a hit rate.
"""
from __future__ import annotations

import copy
import os

from .validate import clean_claims, _numbers  # noqa: F401  (clean_claims used by post_b)

SHADOW_WINDOW_H = 8
SHADOW_DAILY_CAP = int(os.environ.get("MODELROOM_AI_SHADOW_DAILY", "450"))
TOTAL_DAILY_CAP = int(os.environ.get("MODELROOM_AI_TOTAL_DAILY", "950"))
REQUESTS_PER_GAME = 3                 # planning estimate (chunks + follow-up)
CATEGORIES = ["model", "minutes_role", "matchup", "injuries", "rest_schedule", "game_script", "price_market", "weather", "news"]


def _sub(text: str, old: str, new: str) -> str:
    assert old in text, old[:60]
    return text.replace(old, new)


def system_a(base: str) -> str:
    s = _sub(base, "the player's last 10 values for that stat, and the model's own pick.",
             "and the player's last 10 values for that stat. The model's preferred side is deliberately NOT given:\n  weigh both sides yourself from the numbers.")
    s = _sub(s, "- Judge both sides yourself. Do not just follow the model's pick.", "- Judge both sides yourself, Over and Under (or each team), from the numbers and the research.")
    s = _sub(s, "- You may recommend a side the model does not pick, and a bet the model rates weakly, when the evidence supports it.",
             "- Neither side is the default. Recommend whichever side the evidence supports, if either.")
    return s


B_RULES = """- Evidence categories. Tag every claim with exactly one category:
  model          the model's projection, chance and edge AND the player's recent games/form (the model is built from
                 recent games, so these are ONE category, never two)
  minutes_role   expected minutes/snaps, starting role, usage
  matchup        the opponent's defense for this stat
  injuries       teammates or opponents out or limited, from the research items
  rest_schedule  rest days, back-to-backs, travel
  game_script    pace, expected margin, blowout risk
  price_market   the sportsbook price compared with the model (priced bets only)
  weather        NFL weather
  news           an outside report in RESEARCH that the model's inputs do not already contain
- Decide "recommend" only when claims from at least THREE DIFFERENT categories point to the same side ("model" counts
  once however many statements use it), the model's chance for that side is clearly better than a coin flip (or than
  the price implies), and nothing important is unresolved. Otherwise "pass", naming the side you lean to.
- For every recommendation give strongest_counter: the single strongest argument against it, with citations. If you
  find no credible argument against it, say so plainly and set credible to false. Never invent counter-evidence.
- quality: "high" only if at least one claim rests on a research item (news or injuries) the model does not already use
  AND the strongest counter-argument is weak; "medium" if the case is the model plus at least two other categories;
  otherwise "low". Three statements are not stronger evidence than one if they say the same thing.
- Never recommend a player listed Out on a confirmed source."""


def system_b(base: str) -> str:
    i, j = base.index("- What counts as evidence:"), base.index("- You may recommend a side the model does not pick")
    s = base[:i] + B_RULES + "\n" + base[j:]
    return _sub(s, "- quality: how solid the evidence is (high / medium / low).", "- quality: as defined above.")


def schema_b(base: dict) -> dict:
    s = copy.deepcopy(base)
    ev = s["properties"]["evaluations"]["items"]["properties"]
    claim = {"type": "object", "properties": {"text": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}},
                                              "category": {"type": "string", "enum": CATEGORIES}}, "required": ["text", "cites", "category"]}
    ev["evidence_for"] = {"type": "array", "items": claim}
    ev["evidence_against"] = {"type": "array", "items": claim}
    ev["strongest_counter"] = {"type": "object", "properties": {"text": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}},
                                                                 "credible": {"type": "boolean"}}, "required": ["text", "credible"]}
    return s


def post_b(evals: list[dict], raw_by_cid: dict, cmap: dict, research: list[dict], players: dict, notes: list[str]) -> list[dict]:
    """Code-checked version of B's rules on the validated evaluations (claims that failed the number check are gone)."""
    items = {it["id"]: it for it in research}
    for e in evals:
        raw = raw_by_cid.get(e["candidate_id"]) or {}
        cat = {(x.get("text") or "").strip(): x.get("category") for x in raw.get("evidence_for") or []}
        e["categories"] = sorted({cat.get(x["text"]) or "untagged" for x in e["evidence_for"]})
        e["independent_research"] = sum(1 for x in e["evidence_for"] if any(i in items and items[i].get("kind") in ("news", "injury") for i in x["cites"]))
        sc = raw.get("strongest_counter") or {}
        kept = clean_claims([{"text": sc.get("text") or "", "cites": sc.get("cites") or []}], items,
                            _numbers(cmap[e["candidate_id"]]) | _numbers((players or {}).get(cmap[e["candidate_id"]].get("player_id")) or {}), notes, e["candidate_id"])
        e["strongest_counter"] = {**kept[0], "credible": bool(sc.get("credible"))} if kept else None
        if e["decision"] != "recommend":
            continue
        real = [c for c in e["categories"] if c in CATEGORIES]
        if len(real) < 3:
            notes.append(f"{e['candidate_id']}: B: {len(real)} evidence categories (needs 3; model and form count once) -> pass")
            e["decision"], e["rank"] = "pass", None
            continue
        if not e["strongest_counter"]:
            notes.append(f"{e['candidate_id']}: B: no evaluated counter-argument -> pass")
            e["decision"], e["rank"] = "pass", None
            continue
        if e["evidence_quality"] == "high" and not e["independent_research"]:
            notes.append(f"{e['candidate_id']}: B: high without independent research -> medium")
            e["evidence_quality"] = "medium"
    return evals


def variants(base_system: str, base_schema: dict) -> dict[str, dict]:
    return {
        "A": {"name": "A", "version": "shadow-A-1", "system": system_a(base_system), "schema": base_schema, "hide_pick": True},
        "B": {"name": "B", "version": "shadow-B-1", "system": system_b(base_system), "schema": schema_b(base_schema), "post": post_b},
        "C": {"name": "C", "version": "shadow-C-1", "system": base_system, "schema": base_schema, "candidates": "median"},
    }
