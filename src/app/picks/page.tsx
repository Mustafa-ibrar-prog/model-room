import type { Metadata } from "next";
import Link from "next/link";
import { nowMs } from "@/lib/dates";
import { connection } from "next/server";
import { Suspense } from "react";
import { PickCard } from "@/components/gemini/PickCard";
import { PageHeader, TableSkeleton } from "@/components/ui/primitives";
import { liveDeclined, liveRecommendations, pct, ptStamp, ptTime } from "@/lib/gemini/view";
import type { GeminiRun } from "@/lib/gemini/types";
import { getLatestRun } from "@/server/gemini/data";

export const metadata: Metadata = { title: "Gemini Picks" };

/**
 * Gemini Picks (TEST, Moose 2026-11-30): the main picks experience, replacing Pick of the Day in the navigation.
 * Decisions are made and recorded by the TEST refresh before each game (modeling/modelroom/gemini); this page only
 * reads the newest run from the private bucket. A page view never calls Gemini.
 */
export default function PicksPage() {
  return (
    <>
      <PageHeader
        title="Gemini Picks"
        intro="Gemini reads the model's numbers, the sportsbook prices and today's injury reports and news, then recommends only the bets the evidence supports. Some days that's none."
      />
      <Suspense fallback={<div className="mx-auto max-w-3xl px-4 sm:px-6"><TableSkeleton rows={6} /></div>}>
        <Picks />
      </Suspense>
    </>
  );
}

async function Picks() {
  await connection();
  const [nba, nfl] = await Promise.all([getLatestRun("nba"), getLatestRun("nfl")]);
  const now = nowMs();
  return (
    <div className="mx-auto w-full max-w-3xl space-y-10 px-4 pb-16 sm:px-6">
      <League name="NBA" run={nba} now={now} />
      <League name="NFL" run={nfl} now={now} />
      <section className="space-y-2 text-sm text-mute">
        <p>
          Every pick is recorded before its game starts and graded afterwards, wins and losses alike, on the{" "}
          <Link href="/performance?tab=gemini" className="text-ink underline decoration-navy-600 hover:decoration-ink">Performance</Link> page, next to the model&apos;s own picks.
        </p>
        <p className="text-faint">
          The goal is a 70% hit rate over a meaningful number of picks. That is a goal, not a promise: some days will be worse, and a high hit rate does not by itself mean a profit at the prices offered.
          Gemini can&apos;t search the web on our free plan; it reads the sources listed on each card, which this site collects itself.
        </p>
      </section>
    </div>
  );
}

function League({ name, run, now }: { name: string; run: GeminiRun | null; now: number }) {
  if (!run) {
    return (
      <section>
        <h2 className="font-display text-2xl font-700 text-ink">{name}</h2>
        <p className="mt-2 text-mute">No Gemini review has run yet. Picks appear after the next refresh with {name} games in the next 30 hours.</p>
      </section>
    );
  }
  const recs = liveRecommendations(run, now);
  const declined = liveDeclined(run, now);
  const open = run.candidates.filter((c) => Date.parse(c.start_time) > now);
  const games = new Set(open.map((c) => c.game_id)).size;
  return (
    <section>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="font-display text-2xl font-700 text-ink">{name}</h2>
        <p className="text-xs text-faint">
          Reviewed {ptStamp(run.run_at)} · {open.length} bets across {games} games · {run.research.items.length} sources
        </p>
      </div>
      {recs.length ? (
        <div className="mt-4 space-y-4">
          {recs.map((d) => <PickCard key={d.id} d={d} />)}
        </div>
      ) : (
        <div className="mt-4 rounded-xl bg-navy-900 p-5">
          <p className="font-600 text-ink">No recommendation right now.</p>
          <p className="mt-1 text-mute">
            {open.length ? `Gemini reviewed ${open.length} bets and none had enough evidence behind it.` : `No ${name} games with sportsbook lines in the next 30 hours.`}
          </p>
        </div>
      )}
      {declined.length ? (
        <details className="mt-4 rounded-xl bg-navy-900 px-4">
          <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between text-sm font-500 text-mute hover:text-ink">
            <span>Bets Gemini passed on <span className="text-faint">{declined.length}</span></span><span aria-hidden="true">⌄</span>
          </summary>
          <ul className="divide-y divide-navy-700 pb-2">
            {declined.map((d) => (
              <li key={d.id} className="py-3 text-sm">
                <p className="text-ink">
                  <span className="font-600">{d.kind === "prop" ? d.title : d.game}</span> · {d.selectionText}
                  <span className="ml-2 text-xs text-faint">{d.decision === "reject" ? "Rejected" : "Passed"} · model {pct(d.modelProb)} · {ptTime(d.start_time)}</span>
                </p>
                {d.summary ? <p className="mt-0.5 text-mute">{d.summary}</p> : null}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
      {run.information_gaps.length || run.research.errors.length ? (
        <details className="mt-3 rounded-xl bg-navy-900 px-4">
          <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between text-sm font-500 text-mute hover:text-ink">
            <span>What Gemini couldn&apos;t check</span><span aria-hidden="true">⌄</span>
          </summary>
          <ul className="space-y-1 pb-3 text-sm text-mute">
            {run.information_gaps.map((g, i) => <li key={`g${i}`}>• {g}</li>)}
            {run.research.errors.slice(0, 6).map((g, i) => <li key={`e${i}`} className="text-faint">• {g}</li>)}
          </ul>
        </details>
      ) : null}
    </section>
  );
}
