import "server-only";
import { isProduction } from "@/lib/auth-config";
import { pickPm, type PickPm, type PickRef } from "@/lib/gemini/pickPolymarket";
import { liveMarketsOn } from "@/server/markets/polymarketLive";
import { getCatalog } from "@/server/parlay/legs";
import type { League } from "@/types/domain";

export type PickWithGame = PickRef & { id: string; league: League; gameId?: string };

/**
 * Live Polymarket prices for the homepage's Model Picks (TEST, Moose 2026-12-18). Uses the Parlay Builder catalog with
 * live prices for the picks' games (one catalog per league; each Polymarket event is fetched at most once a minute and
 * never stored), so a price follows the market on the next page view after it moves.
 *
 * Returns null in production: Polymarket prices are never shown there and the cards keep their existing text.
 * On TEST with live prices switched off, every pick gets "not loaded" (shown as no Polymarket price, never a
 * sportsbook price).
 */
export async function polymarketForPicks(picks: PickWithGame[], now = new Date()): Promise<Map<string, PickPm> | null> {
  if (isProduction()) return null;
  const out = new Map<string, PickPm>();
  if (!liveMarketsOn()) {
    for (const p of picks) out.set(p.id, { ok: false, why: "not_loaded" });
    return out;
  }
  for (const league of [...new Set(picks.map((p) => p.league))]) {
    const mine = picks.filter((p) => p.league === league);
    const games = [...new Set(mine.map((p) => p.gameId).filter((g): g is string => Boolean(g)))];
    const cat = await getCatalog(league, now, { live: true, games }).catch(() => null);
    for (const p of mine) {
      if (!cat || !p.gameId) out.set(p.id, { ok: false, why: "not_loaded" });
      else out.set(p.id, pickPm(p, cat.cards.get(p.gameId)));
    }
  }
  return out;
}
