import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";
import { PickCard } from "@/components/gemini/PickCard";
import { PageHeader, TableSkeleton } from "@/components/ui/primitives";
import { nowMs } from "@/lib/dates";
import { applyFilters, MARKET_LABEL, pct, ptStamp, ptTime, recommendations, slateDecisions, type Decided, type Filters } from "@/lib/gemini/view";
import type { Slate } from "@/lib/gemini/types";
import { getRanking, getSlate } from "@/server/gemini/data";

export const metadata: Metadata = { title: "Model Picks" };

type SP = Promise<Record<string, string | string[] | undefined>>;

/**
 * Model Picks (TEST, Moose 2026-11-30; public name changed from AI Picks the same day): the central prediction dashboard. Model Room's AI makes the final decision on every
 * bet the statistical models cover (every player prop and game line, priced or model-only). Decisions are made and
 * recorded by the refresh before each game (modeling/modelroom/gemini); this page only reads them. The public site never
 * names the AI vendor.
 */
export default function PicksPage({ searchParams }: { searchParams: SP }) {
  return (
    <>
      <PageHeader
        title="Model Picks"
        intro="Model Room studies every prediction its statistical models make, every player prop and game line, weighs the injury reports, matchups, news and prices, and makes the final call. It only picks what the evidence supports."
      />
      <Suspense fallback={<div className="mx-auto max-w-4xl px-4 sm:px-6"><TableSkeleton rows={6} /></div>}>
        <Dashboard searchParams={searchParams} />
      </Suspense>
    </>
  );
}

const one = (v: string | string[] | undefined) => (typeof v === "string" && v ? v : undefined);

async function Dashboard({ searchParams }: { searchParams: SP }) {
  const sp = await searchParams;
  const [nba, nfl, ranking] = await Promise.all([getSlate("nba"), getSlate("nfl"), getRanking()]);
  const now = nowMs();
  const all = slateDecisions([nba, nfl], ranking, now);
  const f: Filters = { league: one(sp.league) === "nba" || one(sp.league) === "nfl" ? (one(sp.league) as "nba" | "nfl") : undefined,
    game: one(sp.game), player: one(sp.player), market: one(sp.market) };
  const shown = applyFilters(all, f);
  const recs = recommendations(shown);
  const filtered = Boolean(f.league || f.game || f.player || f.market);
  const games = gameList([nba, nfl], now).filter((g) => !f.league || g.league === f.league);
  const markets = [...new Set(all.map((d) => d.market))];

  return (
    <div className="mx-auto w-full max-w-4xl space-y-8 px-4 pb-16 sm:px-6">
      <form method="get" className="grid gap-2 rounded-xl bg-navy-900 p-3 sm:grid-cols-[auto_1fr_auto_1fr_auto] sm:items-center sm:p-4" aria-label="Filter picks">
        <Select name="league" label="League" value={f.league} options={[["", "NBA and NFL"], ["nba", "NBA"], ["nfl", "NFL"]]} />
        <Select name="game" label="Game" value={f.game} options={[["", "All games"], ...games.map((g) => [g.id, `${g.league.toUpperCase()} · ${g.label} · ${ptTime(g.start)}`] as [string, string])]} />
        <Select name="market" label="Market" value={f.market} options={[["", "All markets"], ["props", "Player props"], ["game_lines", "Game lines"], ...markets.map((m) => [m, MARKET_LABEL[m] ?? m] as [string, string])]} />
        <label className="sr-only" htmlFor="player">Player</label>
        <input id="player" name="player" defaultValue={f.player ?? ""} placeholder="Player" className="min-h-11 rounded-lg border border-navy-700 bg-navy-950 px-3 text-sm text-ink placeholder:text-faint focus:border-model focus:outline-none" />
        <div className="flex gap-2">
          <button type="submit" className="min-h-11 rounded-lg bg-ink px-4 text-sm font-600 text-navy-950">Filter</button>
          {filtered ? <Link href="/picks" className="inline-flex min-h-11 items-center rounded-lg border border-navy-700 px-3 text-sm text-mute hover:text-ink">Clear</Link> : null}
        </div>
      </form>

      <Coverage slates={[nba, nfl]} now={now} kept={ranking?.selected ? new Set(ranking.selected) : null} />

      <section aria-labelledby="recs">
        <h2 id="recs" className="font-display text-2xl font-700 text-ink">{filtered ? "Model Picks (filtered)" : "Today's strongest Model Picks"}</h2>
        <p className="mt-1 text-sm text-mute">Ranked across the whole NBA and NFL slate. Every pick is recorded before its game and graded afterwards.</p>
        {recs.length ? (
          <div className="mt-4 space-y-4">{recs.map((d) => <PickCard key={d.id} d={d} />)}</div>
        ) : (
          <div className="mt-4 rounded-xl bg-navy-900 p-5">
            <p className="font-600 text-ink">No Model Pick {filtered ? "matches these filters" : "right now"}.</p>
            <p className="mt-1 text-mute">
              {shown.length ? `Model Room evaluated ${shown.filter((d) => !d.notEvaluated).length} bets here and passed on all of them: the evidence wasn't strong enough.` : "No games in the next 30 hours have been evaluated yet."}
            </p>
          </div>
        )}
      </section>

      <section aria-labelledby="all">
        <h2 id="all" className="font-display text-xl font-700 text-ink">Every bet evaluated</h2>
        {f.game || f.player ? (
          <Decisions rows={shown} />
        ) : (
          <ul className="mt-3 divide-y divide-navy-700 rounded-xl bg-navy-900">
            {games.map((g) => {
              const rows = applyFilters(all, { ...f, game: g.id });
              const n = rows.filter((d) => !d.notEvaluated).length;
              return (
                <li key={`${g.league}${g.id}`}>
                  <Link href={`/picks?game=${encodeURIComponent(g.id)}${f.market ? `&market=${f.market}` : ""}`} className="flex min-h-14 items-center justify-between gap-3 px-4 py-3 hover:bg-navy-850">
                    <span>
                      <span className="block font-600 text-ink">{g.league.toUpperCase()} · {g.label}</span>
                      <span className="block text-xs text-faint">{ptTime(g.start)} · decided {ptStamp(g.decided)}</span>
                    </span>
                    <span className="text-right text-sm text-mute">
                      {n} of {rows.length} evaluated
                      <span className="block text-xs text-faint">{rows.filter((d) => d.decision === "recommend").length} recommended</span>
                    </span>
                  </Link>
                </li>
              );
            })}
            {!games.length ? <li className="px-4 py-4 text-mute">No games in the next 30 hours.</li> : null}
          </ul>
        )}
      </section>

      <section className="space-y-2 text-sm text-mute">
        <p>
          Results for every recorded pick, wins and losses alike, are on the{" "}
          <Link href="/performance?tab=model-picks" className="text-ink underline decoration-navy-600 hover:decoration-ink">Performance</Link> page, next to the statistical model&apos;s own picks.
        </p>
        <p className="text-faint">
          The goal is a 70% hit rate over a meaningful number of picks. That is a goal, not a promise, and a high hit rate is not the same as a profit at the prices offered.
          Bets marked model-only have no sportsbook line: their line is the model&apos;s own threshold and no price or profit is shown. Research & Evidence comes from the injury reports and news this site collects; Model Picks do not browse the web.
        </p>
      </section>
    </div>
  );
}

function Select({ name, label, value, options }: { name: string; label: string; value?: string; options: [string, string][] }) {
  return (
    <>
      <label className="sr-only" htmlFor={name}>{label}</label>
      <select id={name} name={name} defaultValue={value ?? ""} className="min-h-11 min-w-0 rounded-lg border border-navy-700 bg-navy-950 px-3 text-sm text-ink focus:border-model focus:outline-none">
        {options.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
      </select>
    </>
  );
}

function gameList(slates: (Slate | null)[], now: number) {
  return slates.flatMap((s) => Object.values(s?.games ?? {}))
    .filter((g) => Date.parse(g.game.start_time) > now)
    .map((g) => ({ id: g.game.game_id, league: g.league, label: `${g.game.away} @ ${g.game.home}`, start: g.game.start_time, decided: g.run_at }))
    .sort((a, b) => Date.parse(a.start) - Date.parse(b.start));
}

function Coverage({ slates, now, kept }: { slates: (Slate | null)[]; now: number; kept: Set<string> | null }) {
  return (
    <div className="grid gap-2.5 sm:grid-cols-2">
      {slates.map((s, i) => {
        const lg = i === 0 ? "NBA" : "NFL";
        const gs = Object.values(s?.games ?? {}).filter((g) => Date.parse(g.game.start_time) > now);
        const opp = gs.reduce((a, g) => a + g.coverage.opportunities, 0);
        const ev = gs.reduce((a, g) => a + g.coverage.evaluated, 0);
        const priced = gs.reduce((a, g) => a + g.coverage.priced, 0);
        const rec = gs.reduce((a, g) => a + g.evaluations.filter((e) => e.decision === "recommend" && (!kept || kept.has(e.candidate_id))).length, 0);
        return (
          <div key={lg} className="rounded-xl bg-navy-900 px-4 py-3">
            <p className="text-sm font-600 text-ink">{lg}</p>
            {gs.length ? (
              <p className="mt-0.5 text-sm text-mute">
                {ev.toLocaleString("en-US")} of {opp.toLocaleString("en-US")} bets evaluated across {gs.length} games · {rec} recommended
                <span className="block text-xs text-faint">{priced.toLocaleString("en-US")} with a sportsbook price, the rest model-only · updated {ptStamp(s?.updated_at)}</span>
              </p>
            ) : (
              <p className="mt-0.5 text-sm text-mute">No {lg} games in the next 30 hours.</p>
            )}
          </div>
        );
      })}
    </div>
  );
}

function Decisions({ rows }: { rows: Decided[] }) {
  if (!rows.length) return <p className="mt-3 text-mute">Nothing matches these filters.</p>;
  const sorted = [...rows].sort((a, b) => (a.decision === b.decision ? 0 : a.decision === "recommend" ? -1 : 1) || a.title.localeCompare(b.title) || a.marketLabel.localeCompare(b.marketLabel));
  return (
    <ul className="mt-3 divide-y divide-navy-700 rounded-xl bg-navy-900">
      {sorted.map((d) => (
        <li key={d.id} className="px-4 py-3 text-sm">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <p className="text-ink">
              <span className="font-600">{d.title}</span> <span className="text-faint">· {d.marketLabel}</span>
            </p>
            <span className={`rounded-full px-2.5 py-0.5 text-xs font-600 ${d.decision === "recommend" ? "bg-good/15 text-good" : "bg-navy-800 text-mute"}`}>
              {d.decision === "recommend" ? "Model Pick" : d.notEvaluated ? "Not evaluated" : d.capped ? "Not in today's top 10" : "Pass"}
            </span>
          </div>
          <p className="mt-0.5 text-mute">
            {d.notEvaluated ? "No decision was recorded for this bet; it counts as a pass." : <>{d.decision === "recommend" ? "Pick" : d.capped ? "Ranked outside the top 10" : "Leans"}: <span className="text-ink">{d.selectionText}</span></>}
            <span className="text-faint"> · statistical model {pct(d.modelProb)} for that side{d.agrees ? "" : " (it prefers the other side)"} · {d.priced ? `price ${d.price ?? "not captured"}` : "no sportsbook price"}</span>
          </p>
          {d.reason || d.summary ? <p className="mt-0.5 text-mute">{d.reason || d.summary}</p> : null}
        </li>
      ))}
    </ul>
  );
}
