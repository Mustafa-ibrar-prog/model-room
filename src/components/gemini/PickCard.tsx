import { Fragment, type ReactNode } from "react";
import { Badge } from "@/components/results/ResultCards";
import type { PickResult } from "@/types/history";
import { american, pct, ptStamp, ptTime, type CardData } from "@/lib/gemini/view";
import type { Claim, ResearchItem } from "@/lib/gemini/types";

/**
 * One AI decision (TEST, Moose 2026-11-30; the public site never names the AI vendor). The top is for everyone: the pick, the model's number, the price, one
 * sentence of why, the news that matters and how solid the evidence is. Everything else sits behind "Research sources",
 * "Model details", "Market details", "Evidence against" and "Advanced analysis". Model numbers are teal, market numbers
 * blue; nothing on the card is a number the AI made up (the refresh drops any claim it cannot source).
 */
const QUALITY: Record<CardData["quality"], { label: string; cls: string }> = {
  high: { label: "Strong evidence", cls: "border-good/40 text-good" },
  medium: { label: "Some evidence", cls: "border-edge/40 text-edge" },
  low: { label: "Thin evidence", cls: "border-navy-600 text-mute" },
};
const STATUS: Record<string, string> = { confirmed: "Confirmed", unconfirmed: "Unconfirmed", conflicting: "Conflicting", reported: "Reported" };
const RES: Record<string, PickResult> = { win: "hit", loss: "miss", push: "push", void: "void", cancelled: "cancelled", pending: "pending" };

function Fold({ title, children, count }: { title: string; children: ReactNode; count?: number }) {
  return (
    <details className="group border-t border-navy-700 first:border-t-0">
      <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between py-2 text-sm font-500 text-mute hover:text-ink">
        <span>{title}{count != null ? <span className="ml-1.5 text-faint">{count}</span> : null}</span>
        <span aria-hidden="true" className="text-faint transition-transform group-open:rotate-180">⌄</span>
      </summary>
      <div className="pb-3 text-sm leading-relaxed text-ink">{children}</div>
    </details>
  );
}

function Cites({ ids, sources }: { ids: string[]; sources: ResearchItem[] }) {
  const s = ids.map((i) => sources.find((x) => x.id === i)).filter(Boolean) as ResearchItem[];
  const other = ids.filter((i) => i === "model" || i === "stats" || i === "market");
  if (!s.length && !other.length) return null;
  return (
    <span className="ml-1 text-xs text-faint">
      ({[...s.map((x) => x.source), ...other.map((o) => (o === "market" ? "sportsbook price" : "Model Room data"))].join(", ")})
    </span>
  );
}

function Claims({ items, sources, empty }: { items: Claim[]; sources: ResearchItem[]; empty: string }) {
  if (!items.length) return <p className="text-mute">{empty}</p>;
  return (
    <ul className="space-y-1.5">
      {items.map((c, i) => (
        <li key={i} className="pl-3 [text-indent:-0.75rem]">
          <span className="text-faint">•</span> {c.text}
          <Cites ids={c.cites} sources={sources} />
        </li>
      ))}
    </ul>
  );
}

export function PickCard({ d, showResult = false }: { d: CardData; showResult?: boolean }) {
  const q = QUALITY[d.quality];
  const news = d.findings.slice(0, 2);
  return (
    <article id={d.id} className="scroll-mt-20 rounded-xl bg-navy-900 p-4 sm:p-5">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-xs text-faint">
            {d.league.toUpperCase()} · {d.game} · {ptTime(d.start_time)}
          </p>
          <h3 className="mt-1 truncate font-display text-xl font-700 text-ink">{d.title}</h3>
          <p className="text-sm text-mute">{d.marketLabel}{d.team && d.kind === "prop" ? ` · ${d.team}` : ""}</p>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1.5">
          {d.rank != null && !showResult ? <span className="rounded-full bg-navy-800 px-2.5 py-1 text-xs font-600 text-ink">#{d.rank}</span> : null}
          {showResult && d.result ? <Badge result={RES[d.result] ?? "pending"} /> : null}
        </div>
      </div>

      <p className="mt-3 font-display text-2xl font-700 leading-tight text-ink">{d.selectionText}</p>

      <dl className="mt-3 grid grid-cols-3 gap-2 text-sm">
        <div className="rounded-lg bg-navy-850 p-2.5">
          <dt className="text-xs text-faint">Model</dt>
          <dd className="mt-0.5 font-600 text-model">{d.modelProjection ?? "—"}</dd>
        </div>
        <div className="rounded-lg bg-navy-850 p-2.5">
          <dt className="text-xs text-faint">Model chance</dt>
          <dd className="mt-0.5 font-600 text-model">{pct(d.modelProb)}</dd>
        </div>
        <div className="rounded-lg bg-navy-850 p-2.5">
          <dt className="text-xs text-faint">Price</dt>
          <dd className={`mt-0.5 font-600 ${d.price == null ? "text-faint" : "text-market"}`}>{d.priced ? american(d.price) ?? "Not captured" : "No sportsbook price"}</dd>
        </div>
      </dl>

      {showResult && d.result && d.result !== "pending" ? (
        <p className="mt-2 text-sm text-mute">
          {d.kind === "prop" && d.actual != null ? <>Actual: <span className="text-ink">{d.actual}</span>. </> : null}
          {d.final ? <>Final: {d.game.split(" @ ")[0]} {d.final.away}, {d.game.split(" @ ")[1]} {d.final.home}. </> : null}
          {d.units != null ? <>Result at the recorded price: <span className={d.units >= 0 ? "text-good" : "text-danger"}>{d.units > 0 ? "+" : ""}{d.units} units</span>.</> : null}
        </p>
      ) : null}

      {d.summary ? <p className="mt-3 leading-relaxed text-ink">{d.summary}</p> : null}

      {news.length ? (
        <ul className="mt-2.5 space-y-1 text-sm text-mute">
          {news.map((n, i) => (
            <li key={i}>
              <span className="text-faint">News:</span> {n.text}
              <Cites ids={n.cites} sources={d.sources} />
            </li>
          ))}
        </ul>
      ) : null}

      <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
        <span className={`rounded-full border px-2.5 py-1 font-500 ${q.cls}`}>{q.label}</span>
        <span className="rounded-full border border-navy-700 px-2.5 py-1 text-mute">
          {d.agrees ? "Agrees with the statistical model" : "Differs from the statistical model"}
        </span>
        <span className={`rounded-full border px-2.5 py-1 ${d.priced ? "border-market/40 text-market" : "border-navy-600 text-faint"}`}>
          {d.priced ? "Sportsbook price" : "Model-only: no sportsbook line"}
        </span>
        {d.risks[0] ? <span className="text-mute">Main risk: {d.risks[0]}</span> : null}
      </div>

      <div className="mt-3">
        <Fold title="Research & Evidence" count={d.sources.length}>
          {d.sources.length ? (
            <ul className="space-y-2.5">
              {d.sources.map((s) => (
                <li key={s.id}>
                  <p>{s.text}</p>
                  <p className="mt-0.5 text-xs text-faint">
                    {s.url ? <a href={s.url} target="_blank" rel="noopener noreferrer" className="underline decoration-navy-600 hover:text-ink">{s.source}</a> : s.source}
                    {" · "}{STATUS[s.status] ?? s.status}
                    {s.published ? ` · published ${ptStamp(s.published)}` : ""}
                    {` · retrieved ${ptStamp(s.retrieved)}`}
                  </p>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-mute">No outside source was needed for this one; it rests on the model and market numbers.</p>
          )}
        </Fold>
        <Fold title="Model details">
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-faint">Model chance for this side</dt><dd className="text-model">{pct(d.modelProb)}</dd>
            {d.pushProb ? (<><dt className="text-faint">Chance of a push</dt><dd className="text-model">{pct(d.pushProb)}</dd></>) : null}
            <dt className="text-faint">Statistical model&apos;s side</dt><dd>{d.modelPick ? (d.agrees ? "Same side" : "The other side") : "—"}</dd>
            <dt className="text-faint">Model rank on the slate</dt><dd>#{d.modelRank}</dd>
            {d.modelDetails.map((x) => (<Fragment key={x.label}><dt className="text-faint">{x.label}</dt><dd>{x.value}</dd></Fragment>))}
          </dl>
        </Fold>
        <Fold title="Market details">
          {!d.priced ? (
            <p className="text-mute">
              No sportsbook line or price was available for this bet. {d.line != null ? `${d.line} is the model's own threshold, not a sportsbook line. ` : ""}
              No profit or loss is counted for it.
            </p>
          ) : (
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-faint">Line</dt><dd className="text-market">{d.line ?? "Moneyline"}</dd>
            <dt className="text-faint">Price</dt><dd className="text-market">{american(d.price) ?? "Not captured at this line"}</dd>
            <dt className="text-faint">Market chance (no vig)</dt><dd className="text-market">{pct(d.marketProb)}</dd>
            <dt className="text-faint">Model minus market</dt><dd className="text-edge">{d.edge == null ? "—" : `${d.edge > 0 ? "+" : ""}${Math.round(d.edge * 100)} points`}</dd>
            <dt className="text-faint">Books</dt><dd>{d.priceBooks ?? "—"}</dd>
            <dt className="text-faint">Prices captured</dt><dd>{ptStamp(d.priceAt)}</dd>
          </dl>
          )}
          <p className="mt-2 text-xs text-faint">Prices are the consensus of US sportsbooks from The Odds API. A price is never estimated.</p>
        </Fold>
        <Fold title="Evidence against" count={d.evidenceAgainst.length + d.risks.length}>
          <Claims items={d.evidenceAgainst} sources={d.sources} empty="Nothing found that points the other way." />
          {d.risks.length ? (
            <>
              <p className="mt-2.5 text-xs text-faint">Risks</p>
              <ul className="mt-1 space-y-1">{d.risks.map((r, i) => <li key={i}>• {r}</li>)}</ul>
            </>
          ) : null}
        </Fold>
        <Fold title="Model Analysis">
          <p className="text-xs text-faint">Why it&apos;s a pick</p>
          <Claims items={d.evidenceFor} sources={d.sources} empty="—" />
          {d.modelMissing ? (<><p className="mt-2.5 text-xs text-faint">What the model may be missing</p><p>{d.modelMissing}</p></>) : null}
          {d.adjustment && d.adjustment.direction !== "none" ? (
            <>
              <p className="mt-2.5 text-xs text-faint">View on the statistical model&apos;s number (not validated, not used)</p>
              <p>
                Thinks the model is {d.adjustment.direction === "higher" ? "too low" : "too high"}
                {d.adjustment.projection != null ? `; its own projection: ${Math.round(d.adjustment.projection)}` : ""}
                {d.adjustment.probability != null ? `; its own chance: about ${pct(d.adjustment.probability)}` : ""}. {d.adjustment.reason}
              </p>
            </>
          ) : null}
          <p className="mt-2.5 text-xs text-faint">
            Model Decision made {ptStamp(d.decidedAt)}{d.versions && d.versions > 1 ? ` (latest of ${d.versions} decisions before the start)` : ""}.
            The statistical model&apos;s probability is the calibrated number; the Model Decision is recorded separately.
          </p>
        </Fold>
      </div>
    </article>
  );
}
