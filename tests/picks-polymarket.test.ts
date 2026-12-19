/**
 * Homepage Model Picks (TEST): each card shows the Polymarket price for the pick's exact outcome, YES for Over and NO
 * for Under, and "No Polymarket price available" (never a sportsbook price) when there is no matching, open,
 * two-sided contract.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NO_PM_PRICE, pickPm, pickPmText, propContractLine, type PickRef } from "@/lib/gemini/pickPolymarket";
import { fromRun } from "@/lib/gemini/view";
import type { Candidate, Evaluation } from "@/lib/gemini/types";
import type { GameCard, PropCard } from "@/lib/parlay/types";

const AT = "2026-12-18T23:00:00Z";
const grid = { k0: 10, step: 1, p: Array.from({ length: 31 }, (_, i) => Math.round((1 / (1 + Math.exp((i - 14) / 3))) * 10000) / 10000) };
const open = (line: number, bid: number | null, ask: number | null, status = "open") => ({ line, bid, ask, status, updatedAt: AT });

function prop(over: Partial<PropCard> = {}): PropCard {
  return {
    key: "g1~p1~points", league: "nba", gameId: "g1", playerId: "p1", playerName: "Ann Able", team: "AAA", opp: "BBB",
    market: "points", label: "Points", noun: "points", projection: 24.2, grid, ladder: {}, thresholds: [20, 22, 24, 25, 26],
    bookLine: 21.5, quotes: [{ book: "dk", title: "DraftKings", line: 21.5, over: -150, under: 120, lastUpdate: null }],
    pm: [open(22, 0.6, 0.64), open(25, 0.4, 0.44)], pmFetchedAt: AT, values: null, injury: null, support: null, usage: null, legIds: [], ...over,
  };
}
function game(kind: GameCard["kind"], over: Partial<GameCard> = {}): GameCard {
  return {
    league: "nba", gameId: "g1", kind, home: "AAA", away: "BBB", consensus: kind === "moneyline" ? null : kind === "spread" ? -3.5 : 221.5,
    lines: [], model: kind === "moneyline" ? { homeWin: 0.6 } : { mean: kind === "spread" ? 4 : 224, sd: 12 }, atConsensus: null,
    consensusPrice: null, books: [{ book: "dk", title: "DraftKings", line: null, home: -140, away: 120, lastUpdate: null }], pm: [], pmFetchedAt: AT, ...over,
  };
}
const cards = (props: PropCard[] = [prop()], games: GameCard[] = []) => ({ props, games });
const pick = (over: Partial<PickRef> = {}): PickRef => ({ kind: "prop", market: "points", line: 25, lineKind: "model_threshold", selection: "over", playerId: "p1", ...over });

describe("player props: matching market and contract side", () => {
  it("model threshold Over K picks the YES side of the K+ contract", () => {
    const q = pickPm(pick(), cards());
    expect(q).toEqual({ ok: true, contract: "Yes", line: 25, price: 0.42, bid: 0.4, ask: 0.44, updatedAt: AT });
    expect(pickPmText(q)).toBe("Polymarket Yes 42¢");
  });

  it("model threshold Under K picks the NO side of the same contract (1 - YES ask / 1 - YES bid)", () => {
    const q = pickPm(pick({ selection: "under" }), cards());
    expect(q).toMatchObject({ ok: true, contract: "No", line: 25, bid: 0.56, ask: 0.6, price: 0.58 });
    expect(pickPmText(q)).toBe("Polymarket No 58¢");
  });

  it("a half-point sportsbook line L maps to the (L+0.5)+ contract, Over = YES and Under = NO", () => {
    expect(propContractLine(21.5, "book")).toBe(22);
    expect(pickPmText(pickPm(pick({ line: 21.5, lineKind: "book" }), cards()))).toBe("Polymarket Yes 62¢");
    expect(pickPmText(pickPm(pick({ line: 21.5, lineKind: "book", selection: "under" }), cards()))).toBe("Polymarket No 38¢");
  });

  it("uses this player and this stat only, never another player's or another stat's contract", () => {
    const other = prop({ key: "g1~p2~points", playerId: "p2", pm: [open(25, 0.1, 0.12)] });
    const reb = prop({ key: "g1~p1~rebounds", market: "rebounds", pm: [open(25, 0.9, 0.92)] });
    expect(pickPmText(pickPm(pick(), cards([other, reb, prop()])))).toBe("Polymarket Yes 42¢");
    expect(pickPm(pick({ market: "assists" }), cards([other, reb, prop()]))).toEqual({ ok: false, why: "no_market" });
  });

  it("works the same for NFL props", () => {
    const nfl = prop({ league: "nfl", key: "g9~p9~receiving_yards", gameId: "g9", playerId: "p9", market: "receiving_yards", pm: [open(60, 0.47, 0.51)] });
    const p = pick({ market: "receiving_yards", playerId: "p9", line: 59.5, lineKind: "book" });
    expect(pickPmText(pickPm(p, cards([nfl])))).toBe("Polymarket Yes 49¢");
  });
});

describe("player props: missing markets", () => {
  it("no contract at the pick's exact threshold: no price (a neighbouring line is never used)", () => {
    const q = pickPm(pick({ line: 24 }), cards());
    expect(q).toEqual({ ok: false, why: "no_contract" });
    expect(pickPmText(q)).toBe(NO_PM_PRICE);
  });
  it("player has no Polymarket contracts at all", () => {
    expect(pickPm(pick(), cards([prop({ pm: [] })]))).toEqual({ ok: false, why: "no_market" });
  });
  it("player or game not in the catalog", () => {
    expect(pickPm(pick({ playerId: "nobody" }), cards())).toEqual({ ok: false, why: "no_market" });
    expect(pickPm(pick(), undefined)).toEqual({ ok: false, why: "no_market" });
  });
  it("a whole-number sportsbook line can push, so no contract is the same outcome", () => {
    expect(propContractLine(22, "book")).toBeNull();
    expect(pickPm(pick({ line: 22, lineKind: "book" }), cards())).toEqual({ ok: false, why: "push_line" });
  });
  it("never falls back to the sportsbook price the card data carries", () => {
    const c = prop({ pm: [] });
    expect(c.quotes[0].over).toBe(-150);
    expect(pickPmText(pickPm(pick({ line: 21.5, lineKind: "book" }), cards([c])))).toBe("No Polymarket price available");
  });
});

describe("stale or unavailable prices", () => {
  it("live prices not loaded", () => {
    expect(pickPm(pick(), cards([prop({ pmFetchedAt: null })]))).toEqual({ ok: false, why: "not_loaded" });
  });
  it("closed or suspended contract", () => {
    expect(pickPm(pick(), cards([prop({ pm: [open(25, 0.4, 0.44, "closed")] })]))).toEqual({ ok: false, why: "no_price" });
    expect(pickPm(pick(), cards([prop({ pm: [open(25, 0.4, 0.44, "suspended")] })]))).toEqual({ ok: false, why: "no_price" });
  });
  it("one-sided book (no bid or no ask): no price, for either side", () => {
    expect(pickPm(pick(), cards([prop({ pm: [open(25, null, 0.44)] })]))).toEqual({ ok: false, why: "no_price" });
    expect(pickPm(pick({ selection: "under" }), cards([prop({ pm: [open(25, 0.4, null)] })]))).toEqual({ ok: false, why: "no_price" });
  });
  it("crossed book (bid above ask): no price", () => {
    expect(pickPm(pick(), cards([prop({ pm: [open(25, 0.5, 0.45)] })]))).toEqual({ ok: false, why: "no_price" });
  });
});

describe("game-line picks reuse the existing exact game matching", () => {
  it("total: Over = YES, Under = NO on a half-point line", () => {
    const t = game("total", { pm: [{ team: null, line: 221.5, bid: 0.52, ask: 0.55, status: "open", updatedAt: AT }] });
    const g = { kind: "game" as const, market: "total", line: 221.5, lineKind: "book" };
    expect(pickPmText(pickPm({ ...g, selection: "over" }, cards([], [t])))).toBe("Polymarket Yes 54¢");
    expect(pickPmText(pickPm({ ...g, selection: "under" }, cards([], [t])))).toBe("Polymarket No 47¢");
  });
  it("spread: the picked team's own contract is YES; the other team's contract is used as NO only on half-point lines", () => {
    const own = game("spread", { pm: [{ team: "home", line: -3.5, bid: 0.5, ask: 0.53, status: "open", updatedAt: AT }] });
    expect(pickPmText(pickPm({ kind: "game", market: "spread", line: -3.5, lineKind: "book", selection: "home" }, cards([], [own])))).toBe("Polymarket Yes 52¢");
    expect(pickPmText(pickPm({ kind: "game", market: "spread", line: -3.5, lineKind: "book", selection: "away" }, cards([], [own])))).toBe("Polymarket No 49¢");
  });
  it("winner: the picked team's own contract only", () => {
    const ml = game("moneyline", { pm: [{ team: "away", line: null, bid: 0.38, ask: 0.4, status: "open", updatedAt: AT }] });
    const g = { kind: "game" as const, market: "moneyline", line: null, lineKind: "book" };
    expect(pickPmText(pickPm({ ...g, selection: "away" }, cards([], [ml])))).toBe("Polymarket Yes 39¢");
    expect(pickPm({ ...g, selection: "home" }, cards([], [ml]))).toEqual({ ok: false, why: "no_contract" });
  });
  it("no game contracts", () => {
    expect(pickPm({ kind: "game", market: "total", line: 221.5, lineKind: "book", selection: "over" }, cards([], [game("total")]))).toEqual({ ok: false, why: "no_market" });
  });
});

describe("the card keeps its own pick data", () => {
  it("fromRun carries the game, player and the side the card shows, and leaves the model numbers as recorded", () => {
    const c = {
      id: "g1|p1|points", league: "nba", kind: "prop", game_id: "g1", start_time: "2026-12-19T03:00:00Z", home: "AAA", away: "BBB", game: "BBB @ AAA",
      market: "points", player: "Ann Able", player_id: "p1", team: "AAA", line: 25, line_kind: "model_threshold", model: { mean: 24.2 },
      sides: { over: { model_prob: 0.69, price: null, market_prob_novig: null, edge: null }, under: { model_prob: 0.31, price: null, market_prob_novig: null, edge: null } },
      price_source: { name: null, kind: "no sportsbook price: model threshold", books: 0, captured_at: null }, model_pick: "over", model_rank: 1,
    } as unknown as Candidate;
    const e = { candidate_id: c.id, decision: "recommend", selection: "under", rank: 1, evidence_quality: "medium", summary: "", evidence_for: [], evidence_against: [],
      research_findings: [], risks: [], model_missing: "", disagrees_with_model: true, proposed_adjustment: { direction: "none", probability: null, reason: "", validated: false } } as unknown as Evaluation;
    const d = fromRun(c, e, [], AT);
    expect([d.gameId, d.playerId, d.selection, d.selectionText, d.modelProb, d.line, d.lineKind]).toEqual(["g1", "p1", "under", "Under 25 points", 0.31, 25, "model_threshold"]);
    expect(pickPmText(pickPm(d, cards()))).toBe("Polymarket No 58¢");
  });
});

describe("loader: TEST only, and prices follow the market data", () => {
  const getCatalog = vi.fn();
  beforeEach(() => {
    vi.resetModules();
    getCatalog.mockReset();
    vi.doMock("@/server/parlay/legs", () => ({ getCatalog }));
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.doUnmock("@/server/parlay/legs");
  });
  const picks = [{ id: "a", league: "nba" as const, gameId: "g1", ...pick() }];

  it("production: null, so the card keeps its existing text and no Polymarket data is fetched", async () => {
    vi.stubEnv("VERCEL_ENV", "production");
    const { polymarketForPicks } = await import("@/server/markets/picksPolymarket");
    expect(await polymarketForPicks(picks)).toBeNull();
    expect(getCatalog).not.toHaveBeenCalled();
  });

  it("TEST with live prices switched off: no Polymarket price (never a sportsbook price)", async () => {
    vi.stubEnv("VERCEL_ENV", "preview");
    vi.stubEnv("MODELROOM_OWNER_LIVE_MARKETS", "off");
    const { polymarketForPicks } = await import("@/server/markets/picksPolymarket");
    expect((await polymarketForPicks(picks))?.get("a")).toEqual({ ok: false, why: "not_loaded" });
    expect(getCatalog).not.toHaveBeenCalled();
  });

  it("TEST: asks the live catalog for the picks' games, and a refreshed market changes the shown price", async () => {
    vi.stubEnv("VERCEL_ENV", "preview");
    const { polymarketForPicks } = await import("@/server/markets/picksPolymarket");
    getCatalog.mockResolvedValueOnce({ cards: new Map([["g1", cards()]]) });
    expect(pickPmText((await polymarketForPicks(picks))!.get("a")!)).toBe("Polymarket Yes 42¢");
    expect(getCatalog).toHaveBeenCalledWith("nba", expect.any(Date), { live: true, games: ["g1"] });
    getCatalog.mockResolvedValueOnce({ cards: new Map([["g1", cards([prop({ pm: [open(25, 0.55, 0.57)] })])]]) });
    expect(pickPmText((await polymarketForPicks(picks))!.get("a")!)).toBe("Polymarket Yes 56¢");
  });

  it("TEST: a catalog failure shows no price rather than breaking the page", async () => {
    vi.stubEnv("VERCEL_ENV", "preview");
    const { polymarketForPicks } = await import("@/server/markets/picksPolymarket");
    getCatalog.mockRejectedValueOnce(new Error("boom"));
    expect((await polymarketForPicks(picks))?.get("a")).toEqual({ ok: false, why: "not_loaded" });
  });
});
