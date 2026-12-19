/**
 * Daily cap on official Model Picks (TEST, 2026-12-19): the site shows only the picks the refresh kept (ranking.json
 * "selected"); a recommendation over the cap is shown as not an official pick. Rankings written before the cap have no
 * "selected" and behave exactly as before.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { GeminiResults } from "@/components/gemini/GeminiResults";
import { recommendations, slateDecisions } from "@/lib/gemini/view";
import type { GeminiHistory, Ranking, Slate } from "@/lib/gemini/types";

const NOW = Date.parse("2026-12-20T18:00:00Z");

function slate(league: "nba" | "nfl", n: number, prefix: string): Slate {
  const games: Record<string, unknown> = {};
  for (let i = 0; i < n; i++) {
    const id = `${prefix}${i}|p|points`;
    games[`${prefix}${i}`] = {
      game: { game_id: `${prefix}${i}`, start_time: "2026-12-21T03:00:00Z", home: "AAA", away: "BBB" }, run_at: "2026-12-20T17:00:00Z", research: [], players: {},
      candidates: [{ id, league, kind: "prop", game_id: `${prefix}${i}`, start_time: "2026-12-21T03:00:00Z", home: "AAA", away: "BBB", game: "BBB @ AAA",
        market: "points", player: `P ${i}`, player_id: `p${i}`, team: "AAA", line: 20, line_kind: "model_threshold", model: { mean: 22 },
        sides: { over: { model_prob: 0.6 }, under: { model_prob: 0.4 } }, price_source: { books: 0, captured_at: null }, model_pick: "over", model_rank: i + 1 }],
      evaluations: [{ candidate_id: id, decision: "recommend", selection: "over", rank: 1, evidence_quality: "medium", summary: "", evidence_for: [], evidence_against: [], risks: [], model_missing: "" }],
    };
  }
  return { league, updated_at: "2026-12-20T17:00:00Z", games } as unknown as Slate;
}
const ids = (p: string, n: number) => Array.from({ length: n }, (_, i) => `${p}${i}|p|points`);

describe("site follows the capped official set", () => {
  const nba = slate("nba", 13, "n");
  const nfl = slate("nfl", 3, "f");
  const ranking: Ranking = { updated_at: "x", status: "ok", order: [...ids("n", 13), ...ids("f", 3)], selected: [...ids("n", 10), ...ids("f", 3)], capped: ids("n", 13).slice(10) };

  it("Model Picks page and homepage list only the selected picks: 10 NBA, and NFL's 3 (no filling from NBA)", () => {
    const recs = recommendations(slateDecisions([nba, nfl], ranking, NOW));
    expect(recs.filter((d) => d.league === "nba")).toHaveLength(10);
    expect(recs.filter((d) => d.league === "nfl")).toHaveLength(3);
    expect(recs.map((d) => d.id)).toEqual(ranking.selected);
    expect(recs.slice(0, 3).map((d) => d.id)).toEqual(ids("n", 3));                // the homepage's top 3
  });

  it("a capped recommendation is kept in the game breakdown, marked capped and not as a pick", () => {
    const d = slateDecisions([nba, nfl], ranking, NOW).find((x) => x.id === "n12|p|points")!;
    expect(d).toMatchObject({ decision: "pass", capped: true, globalRank: null, selectionText: "20+ points", modelProb: 0.6 });
  });

  it("a ranking written before the cap (no 'selected') shows every recommendation, as before", () => {
    const old: Ranking = { updated_at: "x", status: "ok", order: ids("n", 13) };
    const recs = recommendations(slateDecisions([nba, null], old, NOW));
    expect(recs).toHaveLength(13);
    expect(recs.some((d) => d.capped)).toBe(false);
  });

  it("an out-of-date ranking that has not seen a new pick shows fewer, never more", () => {
    const stale: Ranking = { ...ranking, selected: ids("n", 9) };
    expect(recommendations(slateDecisions([nba], stale, NOW))).toHaveLength(9);
  });
});

describe("Performance note", () => {
  const h = { league: "nba", generated_at: "x", note: "", picks: [{ id: "a", date: "2026-12-19" }], reviews: [],
    by_date: [{ date: "2026-12-20", gemini: { win: 1, loss: 0, push: 0, void: 0, cancelled: 0, pending: 0, graded: 1, hit_rate: 1, expected: 0.6 }, model_same: {}, model_rule: {} }],
    summary: { gemini: { win: 1, loss: 0, push: 0, void: 0, cancelled: 0, pending: 0, graded: 1, hit_rate: 1, expected: 0.6 }, model_same: { graded: 0, expected: null }, model_rule: { graded: 0 },
      by_market: {}, by_confidence: {}, by_probability: {}, by_agreement: {}, clv: { n: 0, mean: null }, target: { strong: 0.6, acceptable: 0.55, note: "" } } } as unknown as GeminiHistory;
  const render = (cap?: { from: string; per_league_day: number } | null) => {
    try { return renderToStaticMarkup(createElement(GeminiResults, { league: "nba", h, cap })); } catch (e) { return String(e); }
  };
  it("says when the cap started and that earlier days are not capped", () => {
    expect(render({ from: "2026-12-21", per_league_day: 10 })).toContain("From Monday, December 21, 2026, Model Picks are limited to the top 10 per league per day; earlier days are not capped.");
  });
  it("shows nothing before the cap exists", () => {
    expect(render(null)).not.toContain("data-daily-cap");
  });
});
