import { describe, expect, it } from "vitest";
import { applyFilters, fromPick, recommendations, selectionText, slateDecisions } from "@/lib/gemini/view";
import type { Candidate, Evaluation, GeminiPick, Slate } from "@/lib/gemini/types";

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

  it("labels model thresholds honestly", () => {
    const c = { market: "rebounds", line: 8, home: "BOS", away: "NYK", line_kind: "model_threshold" };
    expect(selectionText(c, "over")).toBe("8+ rebounds");
    expect(selectionText(c, "under")).toBe("Under 8 rebounds");
    expect(selectionText({ ...c, market: "anytime_td", line: 1 }, "over")).toBe("Scores a touchdown");
  });

  it("reads every decision from the slate, ranks recommendations across leagues, and filters", () => {
    const now = Date.parse("2026-11-30T20:00:00Z");
    const slate = (league: "nba" | "nfl", gid: string, start: string, cands: Candidate[], evals: Evaluation[]): Slate => ({ league, updated_at: "t", games: { [gid]: {
      league, game: { game_id: gid, start_time: start, home: "BOS", away: "NYK" }, run_at: "2026-11-30T19:30:00Z", status: "ok", candidates: cands, players: { p1: { model_inputs: { projected_minutes: 33.6 } } },
      research: [{ id: "r1", kind: "news", source: "ESPN news", url: "https://x", published: null, retrieved: "t", status: "reported", text: "t" }], evaluations: evals,
      game_notes: "", information_gaps: [], coverage: { opportunities: cands.length, evaluated: evals.length, not_evaluated: 0, priced: 1, by_market: {} } } } });
    const a = cand("g1|p1|points", "2026-12-01T00:00:00Z", { line_kind: "book" });
    const b = cand("g1|p1|rebounds", "2026-12-01T00:00:00Z", { market: "rebounds", line: 8, line_kind: "model_threshold",
      sides: { over: { model_prob: 0.55, price: null, market_prob_novig: null, edge: null }, under: { model_prob: 0.45, price: null, market_prob_novig: null, edge: null } } });
    const c = { ...cand("g2|moneyline", "2026-12-01T18:00:00Z", { kind: "game", market: "moneyline", line: null, line_kind: "book", league: "nfl", player: undefined, player_id: undefined }),
      sides: { home: { model_prob: 0.6, price: -150, market_prob_novig: 0.58, edge: 0.02 }, away: { model_prob: 0.4, price: 130, market_prob_novig: 0.42, edge: -0.02 } } } as Candidate;
    const old = cand("g0|p1|points", "2026-11-30T19:00:00Z");
    const all = slateDecisions([slate("nba", "g1", "2026-12-01T00:00:00Z", [a, b], [ev("g1|p1|points", "pass", null), ev("g1|p1|rebounds", "recommend", 1, "under")]),
      slate("nfl", "g2", "2026-12-01T18:00:00Z", [c], [ev("g2|moneyline", "recommend", 1, "away")]), slate("nba", "g0", "2026-11-30T19:00:00Z", [old], [ev("g0|p1|points", "recommend", 1)])],
      { updated_at: "t", status: "ok", order: ["g2|moneyline", "g1|p1|rebounds"] }, now);
    expect(all.map((d) => d.id).sort()).toEqual(["g1|p1|points", "g1|p1|rebounds", "g2|moneyline"]);       // started games are gone
    const recs = recommendations(all);
    expect(recs.map((d) => d.id)).toEqual(["g2|moneyline", "g1|p1|rebounds"]);                             // the cross-slate ranking
    expect(recs[1]).toMatchObject({ selectionText: "Under 8 rebounds", priced: false, price: null, agrees: false, modelProb: 0.45 });
    expect(recs[0]).toMatchObject({ selectionText: "NYK to win", priced: true, price: 130 });
    expect(recs[1].modelDetails.find((x) => x.label === "Projected minutes")?.value).toBe("34");
    expect(applyFilters(all, { league: "nba", market: "props" }).length).toBe(2);
    expect(applyFilters(all, { market: "game_lines" }).map((d) => d.id)).toEqual(["g2|moneyline"]);
    expect(applyFilters(all, { player: "a pl", market: "rebounds" }).map((d) => d.id)).toEqual(["g1|p1|rebounds"]);
  });

  it("maps a graded pick", () => {
    const p = { ...cand("a", "2026-12-01T00:00:00Z"), date: "2026-11-30", selection: "over", price: -115, price_captured_at: null, price_books: 7, decided_at: "t", first_recommended_at: "t",
      decision_versions: 2, model_prob: 0.62, market_prob: 0.52, edge: 0.1, agrees_with_model: true, rank: 1, evidence_quality: "high", summary: "",
      evidence_for: [], evidence_against: [], research_findings: [], risks: [], model_missing: "", proposed_adjustment: null, sources: [], result: "win", actual: 31,
      final: { home: 110, away: 101 }, units: 0.87, clv: null } as unknown as GeminiPick;
    expect(fromPick(p)).toMatchObject({ result: "win", actual: 31, units: 0.87, selectionText: "Over 24.5 points", versions: 2 });
  });
});

describe("Gemini pick card", () => {
  it("renders the beginner view and every expandable section", async () => {
    const { renderToStaticMarkup } = await import("react-dom/server");
    const { createElement } = await import("react");
    const { PickCard } = await import("@/components/gemini/PickCard");
    const sl: Slate = { league: "nba", updated_at: "t", games: { g1: { league: "nba", game: { game_id: "g1", start_time: "2026-12-01T00:00:00Z", home: "BOS", away: "NYK" },
      run_at: "2026-11-30T19:30:00Z", status: "ok", candidates: [cand("a", "2026-12-01T00:00:00Z", { line_kind: "book" })], players: {}, game_notes: "", information_gaps: [],
      coverage: { opportunities: 1, evaluated: 1, not_evaluated: 0, priced: 1, by_market: {} },
      evaluations: [{ ...ev("a", "recommend", 1), research_findings: [{ text: "Teammate ruled out.", cites: ["r1"] }], risks: ["Blowout"] }],
      research: [{ id: "r1", kind: "injury", source: "NBA official injury report", url: "https://example.com/r.pdf", published: "2026-11-30T15:00:00Z", retrieved: "2026-11-30T15:05:00Z", status: "confirmed", text: "Teammate X: Out." }] } } };
    const d = recommendations(slateDecisions([sl], null, Date.parse("2026-11-30T20:00:00Z")))[0];
    const html = renderToStaticMarkup(createElement(PickCard, { d }));
    for (const s of ["Over 24.5 points", "27 points", "62%", "-115", "Sportsbook price", "Research &amp; Evidence", "Model details", "Market details", "Evidence against", "Model Analysis", "NBA official injury report", "Confirmed", "Main risk: Blowout", "Model Decision made"]) {
      expect(html).toContain(s);
    }
    expect(html).not.toMatch(/gemini|google|\bAI\b/i);
  });
});

describe("Performance Gemini tab", () => {
  it("renders the records, date navigation and graded cards", async () => {
    const { renderToStaticMarkup } = await import("react-dom/server");
    const { createElement } = await import("react");
    const { GeminiResults } = await import("@/components/gemini/GeminiResults");
    const R = (win: number, loss: number) => ({ win, loss, push: 0, void: 0, pending: 0, cancelled: 0, graded: win + loss, hit_rate: win / (win + loss), ci95: [0.3, 0.9] as [number, number], expected: 0.6, units: 1.2, priced: win + loss, roi: 0.1 });
    const pick = { ...cand("a", "2026-12-01T00:00:00Z"), date: "2026-11-30", selection: "over", price: -115, price_captured_at: null, price_books: 7, decided_at: "2026-11-30T23:30:00Z",
      first_recommended_at: "t", decision_versions: 1, line_kind: "book", model_prob: 0.62, market_prob: 0.52, edge: 0.1, agrees_with_model: true, rank: 1, evidence_quality: "high",
      summary: "Usage up.", evidence_for: [], evidence_against: [], research_findings: [], risks: [], model_missing: "", proposed_adjustment: null, sources: [], result: "win", actual: 31,
      final: { home: 110, away: 101 }, units: 0.87, clv: null };
    const h = { league: "nba", generated_at: "t", note: "", reviews: [{ date: "2026-11-30", status: "ok", patterns: ["Official reports beat rumors."], items: [] }],
      summary: { gemini: R(3, 1), model_same: R(3, 1), model_rule: R(5, 5), by_market: { points: R(3, 1) }, by_confidence: { high: R(3, 1) }, by_probability: { "60-65%": R(3, 1) },
        by_agreement: { "agrees with model": R(3, 1) }, clv: { n: 0, mean: null }, target: { strong: 0.7, acceptable: 0.6, note: "" } },
      by_date: [{ date: "2026-11-30", gemini: R(3, 1), model_same: R(3, 1), model_rule: R(5, 5) }], picks: [pick] };
    const html = renderToStaticMarkup(createElement(GeminiResults, { league: "nba", h: h as never }));
    expect(html).not.toMatch(/gemini|google|\bAI\b/i);
    for (const s of ["Model Picks", "75.0%", "Statistical model&#x27;s own picks (edge 4+)", "50.0%", "Breakdown", "What Model Room learned from this day", "Official reports beat rumors.", "Over 24.5 points", "Actual:", "+0.87 units"]) {
      expect(html).toContain(s);
    }
  });
});
