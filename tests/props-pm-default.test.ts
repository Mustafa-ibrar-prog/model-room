/**
 * NBA props explorer (TEST): each player's threshold picker opens on that player's own Polymarket line when one is
 * offered, shows the model probability and the Polymarket price for the selected threshold, and keeps the old default
 * (and says plainly there is no Polymarket price) when the player has no contract. The Parlay Builder keeps its default.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ExplorerPick, PropRow, pmNote, pmStartK, startK } from "@/components/parlay/Picker";
import { propSelection } from "@/lib/parlay/cardMath";
import type { PropCard } from "@/lib/parlay/types";

// P(points >= k) for k = 10..40, a smooth decreasing curve; the model's coin flip sits near 24.
const grid = { k0: 10, step: 1, p: Array.from({ length: 31 }, (_, i) => Math.round((1 / (1 + Math.exp((i + 10 - 24) / 3))) * 10000) / 10000) };
const at = (k: number) => grid.p[k - grid.k0];

function card(over: Partial<PropCard> = {}): PropCard {
  return {
    key: "g1~p1~points", league: "nba", gameId: "g1", playerId: "p1", playerName: "Ann Able", team: "AAA", opp: "BBB",
    market: "points", label: "Points", noun: "points", projection: 24.2, grid, ladder: {},
    thresholds: [15, 18, 20, 22, 24, 25, 26, 28, 30], bookLine: 21.5,
    quotes: [{ book: "dk", title: "DraftKings", line: 21.5, over: -110, under: -110, lastUpdate: null }],
    pm: [], pmFetchedAt: "2026-12-18T20:00:00Z", values: null, injury: null, support: null, usage: null, legIds: [],
    ...over,
  };
}
const open = (line: number, bid: number | null, ask: number | null) => ({ line, bid, ask, status: "open", updatedAt: null });
const selected = (html: string) => Number(/<option[^>]*selected=""[^>]*value="([\d.]+)"|<option value="([\d.]+)" selected=""/.exec(html)?.slice(1).find(Boolean));
const render = (c: PropCard, league: "nba" | "nfl" = "nba") => renderToStaticMarkup(createElement(ExplorerPick, { c, league, head: null }));

describe("NBA props explorer: threshold opens on the player's Polymarket line", () => {
  it("a player with a Polymarket contract opens on that exact line, not the books' line", () => {
    const c = card({ pm: [open(26, 0.4, 0.44)] });
    expect(startK(c, "polymarket")).toBe(26);
    expect(startK(c)).toBe(22); // Parlay Builder default (books' 21.5 -> 22+) unchanged
    const html = render(c);
    expect(selected(html)).toBe(26);
    const s = propSelection(c, 26, 1);
    expect(s.p).toBe(at(26)); // model probability comes straight from the stored distribution
    expect(html).toContain(`${(at(26) * 100).toFixed(1)}%`);
    expect(pmNote(c, s)).toBe("Polymarket 42.0% (bid 40¢ / ask 44¢)");
    expect(html).toContain("Polymarket 42.0% (bid 40¢ / ask 44¢)");
  });

  it("is per player: two players on the same page open on their own lines", () => {
    const a = card({ pm: [open(26, 0.4, 0.44)] });
    const b = card({ key: "g1~p2~points", playerId: "p2", playerName: "Bo Bell", projection: 18.4, thresholds: [12, 15, 18, 20], bookLine: null, quotes: [], grid, pm: [open(15, 0.7, 0.74)] });
    expect([selected(render(a)), selected(render(b))]).toEqual([26, 15]);
  });

  it("several Polymarket lines: a priced open contract first, then the one nearest the projection", () => {
    expect(pmStartK(card({ pm: [open(20, 0.8, 0.84), open(25, 0.45, 0.5), open(30, 0.1, 0.14)] }))).toBe(25);
    expect(pmStartK(card({ pm: [open(24, null, 0.5), open(28, 0.2, 0.25)] }))).toBe(28); // one-sided 24 loses to priced 28
    expect(pmStartK(card({ pm: [{ ...open(24, 0.5, 0.52), status: "closed" }, open(20, null, 0.7)] }))).toBe(20);
  });

  it("a Polymarket line the card can't price (not a listed threshold) is ignored, not invented", () => {
    const c = card({ pm: [open(27, 0.3, 0.35)] });
    expect(pmStartK(c)).toBeNull();
    expect(startK(c, "polymarket")).toBe(startK(c));
    expect(pmNote(c, propSelection(c, startK(c, "polymarket"), 1))).toBe("No Polymarket market at this threshold (Polymarket lists 27+)");
  });
});

describe("NBA props explorer: players without a Polymarket market", () => {
  it("keeps the existing default and says clearly that there is no Polymarket price", () => {
    const c = card();
    expect(startK(c, "polymarket")).toBe(startK(c));
    const html = render(c);
    expect(selected(html)).toBe(22);
    expect(html).toContain("No Polymarket market for this player");
  });

  it("no books either: the model's coin-flip default is kept", () => {
    const c = card({ bookLine: null, quotes: [] });
    expect(startK(c, "polymarket")).toBe(24);
    expect(selected(render(c))).toBe(24);
  });

  it("live Polymarket prices not loaded: says so rather than claiming no market exists", () => {
    const c = card({ pmFetchedAt: null, pm: [] });
    expect(render(c)).toContain("No Polymarket price available (live Polymarket prices aren&#x27;t loaded)");
  });

  it("a contract with no two-sided price is shown as such, not as a price", () => {
    const c = card({ pm: [open(26, null, 0.44)] });
    expect(pmNote(c, propSelection(c, 26, 1))).toBe("Polymarket has no two-sided price at this threshold (bid none, ask 44¢)");
  });
});

describe("NBA props explorer: changing the threshold by hand", () => {
  it("every listed threshold stays selectable and the numbers follow the selection", () => {
    const c = card({ pm: [open(26, 0.4, 0.44)] });
    const html = render(c);
    for (const k of c.thresholds) expect(html).toContain(`value="${k}"`);
    // what the card shows after the user picks 22 (the books' line): model and market both move to 22
    const s22 = propSelection(c, 22, 1);
    expect(s22.p).toBe(at(22));
    expect(s22.book?.american).toBe(-110);
    expect(pmNote(c, s22)).toBe("No Polymarket market at this threshold (Polymarket lists 26+)");
    // back to 26, and the Under side reads the NO price of the same contract
    expect(pmNote(c, propSelection(c, 26, -1))).toBe("Polymarket 58.0% (bid 56¢ / ask 60¢)");
    expect(propSelection(c, 26, -1).p).toBeCloseTo(1 - at(26), 4);
  });

  it("the model numbers at a threshold don't depend on which threshold the card opened on", () => {
    const withPm = card({ pm: [open(26, 0.4, 0.44)] });
    const without = card();
    for (const k of withPm.thresholds) expect(propSelection(withPm, k, 1).p).toBe(propSelection(without, k, 1).p);
  });
});

describe("Parlay Builder and other leagues keep the old default", () => {
  it("PropRow without a preference opens on the books' line even when Polymarket lists another", () => {
    const c = card({ pm: [open(26, 0.4, 0.44)] });
    const html = renderToStaticMarkup(createElement(PropRow, { c, league: "nba", inSlip: new Set<string>(), onAdd: () => {} }));
    expect(selected(html)).toBe(22);
    expect(html).not.toContain("data-pm-note");
  });
  it("the NFL explorer is unchanged", () => {
    const c = card({ league: "nfl", pm: [open(26, 0.4, 0.44)] });
    expect(selected(render(c, "nfl"))).toBe(22);
  });
});
