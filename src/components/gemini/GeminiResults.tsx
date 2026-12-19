import Link from "next/link";
import { RecordPanel } from "@/components/results/ResultCards";
import { Unavailable } from "@/components/ui/primitives";
import { longDate } from "@/lib/dates";
import { fromPick, MARKET_LABEL } from "@/lib/gemini/view";
import type { GeminiHistory, GRecord } from "@/lib/gemini/types";
import type { PickRecord } from "@/types/history";
import { PickCard } from "./PickCard";

/**
 * Performance -> Model Picks (TEST, Moose 2026-11-30). Same date navigation and look as the other tabs. Official
 * decisions only (the last one recorded before each game), graded on the recorded side, line and price, next to the
 * original model on the same days. Nothing is backfilled or regraded.
 */
const asRecord = (g: GRecord): PickRecord => ({ hit: g.win, miss: g.loss, push: g.push, void: g.void, cancelled: g.cancelled, pending: g.pending, graded: g.graded, hit_rate: g.hit_rate });
const rec = (g: GRecord) => (g.graded ? `${g.win}-${g.loss}${g.push ? `-${g.push}` : ""}` : g.pending ? "pending" : "–");
const rate = (g: GRecord) => (g.hit_rate == null ? "–" : `${Math.round(g.hit_rate * 100)}%`);
const LABEL: Record<string, string> = { ...MARKET_LABEL, high: "Strong evidence", medium: "Some evidence", low: "Thin evidence", "agrees with model": "Agrees with the statistical model", "disagrees with model": "Differs from the statistical model", "sportsbook price": "Sportsbook price", "model only (no price)": "Model-only (no price)" };

export function GeminiResults({ league, h, date: asked, cap }: { league: "nba" | "nfl"; h: GeminiHistory | null; date?: string; cap?: { from: string; per_league_day: number } | null }) {
  const tab = (l: string) => `/performance?tab=model-picks&league=${l}`;
  const toggle = (
    <div className="flex gap-2">
      {(["nba", "nfl"] as const).map((l) => (
        <Link key={l} href={tab(l)} aria-current={l === league ? "page" : undefined}
          className={`rounded-full px-4 py-2 text-sm ${l === league ? "bg-navy-800 font-600 text-ink" : "border border-navy-700 font-500 text-mute hover:text-ink"}`}>
          {l.toUpperCase()}
        </Link>
      ))}
    </div>
  );
  if (!h || !h.picks.length) {
    return (
      <div className="mx-auto w-full max-w-5xl space-y-6 px-4 pb-16 sm:px-6">
        {toggle}
        <Unavailable title={`No ${league.toUpperCase()} Model Picks graded yet`} body="Model Picks appear here once they are recorded before a game, and are graded when the final result is in." />
      </div>
    );
  }
  const s = h.summary;
  const days = h.by_date.filter((d) => d.gemini.graded + d.gemini.pending + d.gemini.void + d.gemini.push > 0);
  const latest = [...days].reverse().find((d) => d.gemini.graded > 0)?.date ?? days.at(-1)?.date ?? null;
  const date = asked && days.some((d) => d.date === asked) ? asked : latest;
  const idx = days.findIndex((d) => d.date === date);
  const earlier = idx > 0 ? days[idx - 1].date : null;
  const later = idx >= 0 && idx < days.length - 1 ? days[idx + 1].date : null;
  const href = (d: string) => `${tab(league)}&date=${d}`;
  const picks = h.picks.filter((p) => p.date === date);
  const review = h.reviews.find((r) => r.date === date && r.status === "ok");
  const short = (d: string) => new Date(`${d}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const weekday = (d: string) => new Date(`${d}T12:00:00Z`).toLocaleDateString("en-US", { weekday: "short", timeZone: "UTC" });
  const arrow = "inline-flex min-h-11 items-center rounded-lg border border-navy-700 px-3.5 text-sm text-mute hover:border-navy-600 hover:text-ink";
  const groups: [string, Record<string, GRecord>][] = [["By evidence", s.by_confidence], ["By market", s.by_market], ["By model chance", s.by_probability], ["With or against the statistical model", s.by_agreement], ["Priced or model-only", (s as { by_price?: Record<string, GRecord> }).by_price ?? {}]];

  return (
    <div className="mx-auto w-full max-w-5xl space-y-6 px-4 pb-16 sm:px-6">
      {toggle}
      {cap ? <p className="text-sm text-mute" data-daily-cap>From {longDate(cap.from)}, Model Picks are limited to the top {cap.per_league_day} per league per day; earlier days are not capped.</p> : null}
      <div className="grid gap-2.5 md:grid-cols-3">
        <RecordPanel label="Model Picks" r={asRecord(s.gemini)} empty="No picks yet" expected={{ all: s.gemini.expected, pre_game: null }} />
        <RecordPanel label="Statistical model, same bets" r={asRecord(s.model_same)} empty="No picks yet" expected={{ all: s.model_same.expected, pre_game: null }} />
        <RecordPanel label="Statistical model's own picks (edge 4+)" r={asRecord(s.model_rule)} empty="No picks yet" expected={{ all: s.model_rule.expected, pre_game: null }} />
      </div>
      <div className="rounded-xl border border-navy-700 px-4 py-3 text-xs leading-relaxed text-mute sm:px-5">
        <p>
          Every Model Pick here was recorded before its game started; the last decision before the start is the official one. Hit rate is wins over wins plus losses.
          {s.gemini.ci95 && s.gemini.graded ? ` With ${s.gemini.graded} settled, the true rate is likely between ${Math.round(s.gemini.ci95[0] * 100)}% and ${Math.round(s.gemini.ci95[1] * 100)}%.` : ""}
          {s.gemini.units != null ? ` At the recorded prices (1 unit a pick): ${s.gemini.units > 0 ? "+" : ""}${s.gemini.units} units over ${s.gemini.priced} priced picks; model-only picks have no price and no profit is counted for them.` : ""}
          {s.clv.n ? ` Price movement after the first recommendation: ${s.clv.mean! > 0 ? "+" : ""}${Math.round(s.clv.mean! * 1000) / 10} points on average (${s.clv.n} picks).` : ""}
        </p>
        <p className="mt-1">The goal is 70% or better over a meaningful number of picks; 60&ndash;70% is an acceptable weaker stretch, below 60% gets investigated. A goal, not a promise.</p>
      </div>

      <details className="rounded-xl bg-navy-900 px-4 sm:px-5">
        <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between text-sm font-500 text-mute hover:text-ink"><span>Breakdown</span><span aria-hidden="true">⌄</span></summary>
        <div className="grid gap-4 pb-4 sm:grid-cols-2">
          {groups.map(([title, g]) => (
            <div key={title}>
              <p className="text-xs text-faint">{title}</p>
              <table className="mt-1 w-full text-sm">
                <tbody>
                  {Object.entries(g).map(([k, v]) => (
                    <tr key={k} className="border-t border-navy-700">
                      <td className="py-1.5 text-mute">{LABEL[k] ?? k}</td>
                      <td className="py-1.5 text-right tabular-nums text-ink">{rec(v)}</td>
                      <td className="py-1.5 text-right tabular-nums text-mute">{rate(v)}</td>
                      <td className="py-1.5 text-right tabular-nums text-faint">{v.expected == null ? "" : `exp. ${Math.round(v.expected * 100)}%`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ))}
        </div>
      </details>

      <nav aria-label="Date" className="rounded-xl bg-navy-900">
        <div className="flex items-center justify-between gap-3 px-3 py-3 sm:px-4">
          {earlier ? <Link href={href(earlier)} className={arrow} aria-label={`Earlier: ${longDate(earlier)}`}>&larr;<span className="ml-1.5 hidden sm:inline">{short(earlier)}</span></Link> : <span className="w-12 sm:w-24" />}
          <div className="min-w-0 text-center">
            <p className="font-display text-2xl font-600 leading-tight text-ink sm:text-[1.7rem]">{date ? longDate(date) : ""}</p>
            {idx >= 0 ? (
              <p className="mt-0.5 text-sm text-mute">
                Model Picks <span className="font-600 text-ink">{rec(days[idx].gemini)}</span> &middot; statistical model <span className="font-600 text-ink">{rec(days[idx].model_rule)}</span>
              </p>
            ) : null}
          </div>
          {later ? <Link href={href(later)} className={arrow} aria-label={`Later: ${longDate(later)}`}><span className="mr-1.5 hidden sm:inline">{short(later)}</span>&rarr;</Link> : <span className="w-12 sm:w-24" />}
        </div>
        <div className="flex gap-1.5 overflow-x-auto border-t border-navy-700 px-3 py-2.5 sm:px-4" aria-label="Recent dates">
          {days.slice(-14).reverse().map((d) => (
            <Link key={d.date} href={href(d.date)} aria-current={d.date === date ? "date" : undefined}
              className={`min-w-[4.4rem] shrink-0 rounded-lg px-2.5 py-1.5 text-center text-xs leading-tight ${d.date === date ? "bg-ink text-navy-950" : "text-mute hover:bg-navy-800 hover:text-ink"}`}>
              <span className="block text-[0.66rem] opacity-70">{weekday(d.date)}</span>
              <span className="block font-600">{short(d.date)}</span>
              <span className="block tabular-nums opacity-80">{rec(d.gemini)}</span>
            </Link>
          ))}
        </div>
      </nav>

      {review ? (
        <details className="rounded-xl bg-navy-900 px-4 sm:px-5">
          <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between text-sm font-500 text-mute hover:text-ink"><span>What Model Room learned from this day</span><span aria-hidden="true">⌄</span></summary>
          <ul className="space-y-1.5 pb-4 text-sm text-ink">
            {review.patterns.map((p, i) => <li key={i}>• {p}</li>)}
            {review.items.map((it) => {
              const p = picks.find((x) => x.id === it.candidate_id);
              return p ? (
                <li key={it.candidate_id} className="text-mute">
                  <span className="text-ink">{p.player ?? p.game}</span>: {it.assessment.replace("_", " ")}
                  {it.what_was_missed ? `. Missed: ${it.what_was_missed}` : ""}{it.wrong_assumption ? `. Wrong assumption: ${it.wrong_assumption}` : ""}{it.too_confident ? ". Too confident." : ""}
                </li>
              ) : null;
            })}
          </ul>
        </details>
      ) : null}

      <div className="space-y-4">
        {picks.map((p) => <PickCard key={p.id} d={fromPick(p)} showResult />)}
      </div>
      <p className="text-xs leading-relaxed text-faint">
        WIN and LOSS are decided by the recorded side and line against the verified final. A player who did not play is VOID. Past results do not predict future ones.
      </p>
    </div>
  );
}
