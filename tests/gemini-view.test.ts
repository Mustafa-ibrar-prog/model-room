import { describe, expect, it } from "vitest";
import { fromPick, liveDeclined, liveRecommendations, selectionText } from "@/lib/gemini/view";
import type { Candidate, Evaluation, GeminiPick } from "@/lib/gemini/types";

const cand = (id: string, start: string, extra: Partial<Candidate> = {}): Candidate => ({
  id, league: "nba", kind: "prop", game_id: "g1", start_time: start, home: "BOS", away: "NYK", game: "NYK @ BOS", market: "points", player: "A Player",
  player_id: "p1", team: "BOS", line: 24.5, model: { mean: 27.4 }, model_pick: "over", model_rank: 3,
  sides: { over: { model_prob: 0.62, price: -115, market_prob_novig: 0.52, edge: 0.1 }, under: { model_prob: 0.38, price: -105, market_prob_novig: 0.48, edge: -0.1 } },
  price_source: { name: "The Odds API", kind: "consensus", books: 7, captured_at: "2026-11-30T15:00:00Z" }, ...extra,
});
const ev = (id: string, decision: Evaluation["decision"], rank: number | null, selection: Evaluation["selection"] = "over"): Evaluation => ({
  candidate_id: id, decision, selection, rank, evidence_quality: "medium", summary: "s", evidence_for: [{ text: "x", cites: ["r1"] }], evidence_against: [],
  research_findings: [], risks: [], model_missing: "", disagrees_with_model: false, proposed_adjustment: { direction: "none", probability: null, reason: "", validated: false },
});

describe("Gemini picks view", () => {
  it("writes the selection from the recorded side and line, never from the model's number", () => {
    const g = { market: "spread", line: -3.5, home: "BOS", away: "NYK" };
    expect(selectionText(g, "home")).toBe("BOS -3.5");
    expect(selectionText(g, "away")).toBe("NYK +3.5");
    expect(selectionText({ ...g, market: "moneyline", line: null }, "away")).toBe("NYK to win");
    expect(selectionText({ ...g, market: "total", line: 214.5 }, "under")).toBe("Under 214.5 total points");
    expect(selectionText({ ...g, market: "points", line: 24.5 }, "over")).toBe("Over 24.5 points");
  });

  it("shows only recommendations for games not started, strongest first, with the model's own numbers", () => {
    const now = Date.parse("2026-11-30T20:00:00Z");
    const run = { candidates: [cand("a", "2026-12-01T00:00:00Z"), cand("b", "2026-12-01T01:00:00Z"), cand("c", "2026-11-30T19:00:00Z"), cand("d", "2026-12-01T01:00:00Z")],
      evaluations: [ev("b", "recommend", 2), ev("a", "recommend", 1, "under"), ev("c", "recommend", 3), ev("d", "pass", null)],
      research: { items: [{ id: "r1", kind: "news", source: "ESPN news", url: "https://x", published: null, retrieved: "t", status: "reported" as const, text: "t" }] },
      run_at: "2026-11-30T19:30:00Z", gemini_model: "gemini-3.8-flash" };
    const recs = liveRecommendations(run, now);
    expect(recs.map((r) => r.id)).toEqual(["a", "b"]);
    expect(recs[0]).toMatchObject({ selectionText: "Under 24.5 points", modelProb: 0.38, price: -105, agrees: false, modelProjection: "27 points" });
    expect(recs[0].sources.map((s) => s.id)).toEqual(["r1"]);
    expect(liveDeclined(run, now).map((d) => [d.id, d.decision])).toEqual([["d", "pass"]]);
  });

  it("maps a graded pick", () => {
    const p = { ...cand("a", "2026-12-01T00:00:00Z"), date: "2026-11-30", selection: "over", price: -115, price_captured_at: null, price_books: 7, decided_at: "t", first_recommended_at: "t",
      decision_versions: 2, gemini_model: "m", model_prob: 0.62, market_prob: 0.52, edge: 0.1, agrees_with_model: true, rank: 1, evidence_quality: "high", summary: "",
      evidence_for: [], evidence_against: [], research_findings: [], risks: [], model_missing: "", proposed_adjustment: null, sources: [], result: "win", actual: 31,
      final: { home: 110, away: 101 }, units: 0.87, clv: null } as unknown as GeminiPick;
    expect(fromPick(p)).toMatchObject({ result: "win", actual: 31, units: 0.87, selectionText: "Over 24.5 points", versions: 2 });
  });
});
