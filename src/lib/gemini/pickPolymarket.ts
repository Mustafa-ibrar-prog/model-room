import { gameSelection, pmSide } from "@/lib/parlay/cardMath";
import type { GameCard, PropCard } from "@/lib/parlay/types";
import type { Side } from "./types";

/**
 * The Polymarket US price for a Model Pick card (homepage, TEST). Pure: the cards come from the Parlay Builder catalog
 * (getCatalog with live prices), whose Polymarket contracts are already matched exactly to this player/team and stat
 * (server/parlay/polymarket.ts). Nothing is approximated: no contract at exactly the pick's outcome, or no two-sided
 * open price on it, means no price. Sportsbook prices are never used here.
 *
 * Which contract is the pick's outcome:
 *   prop, model threshold K   Over = "K or more" = YES of the "K+" contract; Under = "fewer than K" = its NO side
 *   prop, sportsbook line L   only a half-point L: Over L = YES of "(L+0.5)+", Under L = its NO side. A whole-number
 *                             line can push, so no Polymarket contract is the same outcome
 *   game lines                the existing game-line matching (gameSelection): spread and winner contracts for the
 *                             picked team, total Over = YES, Under = NO (half-point lines only)
 * The price shown is the mid of the side's best bid and ask (pmSide's "implied"), as cents.
 */
export interface PickRef {
  kind: "game" | "prop";
  market: string;
  line: number | null;
  lineKind: string;
  selection?: Side | null;
  playerId?: string | null;
}

export type PickPm =
  | { ok: true; contract: "Yes" | "No"; line: number | null; price: number; bid: number; ask: number; updatedAt: string | null }
  | { ok: false; why: "not_loaded" | "no_market" | "no_contract" | "no_price" | "push_line" | "unsupported" };

export const NO_PM_PRICE = "No Polymarket price available";

const eq = (a: number | null | undefined, b: number | null | undefined) => a != null && b != null && Math.abs(a - b) < 1e-9;
const isHalf = (x: number) => Math.abs(Math.abs(x % 1) - 0.5) < 1e-9;

/** The "K+" contract line for a prop pick, or null when no contract can be the same outcome. */
export function propContractLine(line: number | null, lineKind: string): number | null {
  if (line === null) return null;
  if (lineKind === "model_threshold") return line;
  if (lineKind === "book" && isHalf(line)) return line + 0.5;
  return null;
}

export function pickPm(d: PickRef, cards: { props: PropCard[]; games: GameCard[] } | undefined): PickPm {
  if (d.kind === "prop") {
    if (d.selection !== "over" && d.selection !== "under") return { ok: false, why: "unsupported" };
    const card = cards?.props.find((c) => c.playerId === d.playerId && c.market === d.market);
    if (!card) return { ok: false, why: "no_market" };
    if (card.pmFetchedAt === null) return { ok: false, why: "not_loaded" };
    const K = propContractLine(d.line, d.lineKind);
    if (K === null) return { ok: false, why: d.lineKind === "book" ? "push_line" : "unsupported" };
    const contract = card.pm.find((x) => eq(x.line, K));
    if (!contract) return { ok: false, why: card.pm.length ? "no_contract" : "no_market" };
    const yes = d.selection === "over";
    const s = pmSide(contract, yes);
    if (s.implied === null || s.bid === null || s.ask === null) return { ok: false, why: "no_price" };
    return { ok: true, contract: yes ? "Yes" : "No", line: K, price: s.implied, bid: s.bid, ask: s.ask, updatedAt: s.updatedAt };
  }
  const kind = d.market as GameCard["kind"];
  if (kind !== "spread" && kind !== "total" && kind !== "moneyline") return { ok: false, why: "unsupported" };
  const card = cards?.games.find((c) => c.kind === kind);
  if (!card) return { ok: false, why: "no_market" };
  if (card.pmFetchedAt === null) return { ok: false, why: "not_loaded" };
  if (!card.pm.length) return { ok: false, why: "no_market" };
  const side = kind === "total" ? (d.selection === "over" ? 1 : d.selection === "under" ? -1 : 0) : d.selection === "home" ? 1 : d.selection === "away" ? -1 : 0;
  if (!side || (kind !== "moneyline" && d.line === null)) return { ok: false, why: "unsupported" };
  const s = gameSelection(card, d.line, side as 1 | -1).pm;
  if (!s) return { ok: false, why: "no_contract" };
  if (s.implied === null || s.bid === null || s.ask === null) return { ok: false, why: "no_price" };
  // Which side of the matched contract that is: a total's Under and a spread priced from the other team's contract are NO.
  const mine = side > 0 ? d.line ?? 0 : -(d.line ?? 0);
  const own = kind === "moneyline" || (kind === "spread" && card.pm.some((x) => x.team === (side > 0 ? "home" : "away") && eq(x.line, mine)));
  const yes = kind === "total" ? side > 0 : own;
  return { ok: true, contract: yes ? "Yes" : "No", line: d.line, price: s.implied, bid: s.bid, ask: s.ask, updatedAt: s.updatedAt };
}

/** The card's one-line market note: "Polymarket Yes 54¢" or "No Polymarket price available". */
export function pickPmText(q: PickPm): string {
  return q.ok ? `Polymarket ${q.contract} ${Math.round(q.price * 100)}¢` : NO_PM_PRICE;
}
