import { formatProjection } from "@/lib/format";
import type { Candidate, Claim, Evaluation, GeminiPick, GeminiResult, ResearchItem, Side } from "./types";

/** One display shape for a live recommendation (from the latest run) and a recorded, graded one (from history). */
export interface CardData {
  id: string;
  league: "nba" | "nfl";
  kind: "game" | "prop";
  title: string;            // player or matchup
  game: string;
  start_time: string;
  market: string;
  marketLabel: string;
  selectionText: string;
  team: string | null;
  modelProjection: string | null;
  modelProb: number | null;
  otherSideProb: number | null;
  pushProb: number | null;
  marketProb: number | null;
  edge: number | null;
  price: number | null;
  priceBooks: number | null;
  priceAt: string | null;
  line: number | null;
  modelPick: Side | null;
  modelRank: number;
  agrees: boolean;
  rank: number | null;
  quality: "high" | "medium" | "low";
  summary: string;
  findings: Claim[];
  evidenceFor: Claim[];
  evidenceAgainst: Claim[];
  risks: string[];
  modelMissing: string;
  adjustment: Evaluation["proposed_adjustment"] | null;
  sources: ResearchItem[];
  decidedAt: string;
  geminiModel: string | null;
  modelDetails: { label: string; value: string }[];
  result?: GeminiResult;
  actual?: number | null;
  final?: { home: number; away: number } | null;
  units?: number | null;
  versions?: number;
}

const STAT: Record<string, string> = { points: "points", receiving_yards: "receiving yards" };
export const pct = (p: number | null | undefined) => (p == null ? "—" : `${Math.round(p * 100)}%`);
export const american = (a: number | null | undefined) => (a == null ? null : a > 0 ? `+${a}` : `${a}`);
const signed = (n: number) => (n > 0 ? `+${n}` : `${n}`);
export const ptTime = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", weekday: "short", hour: "numeric", minute: "2-digit" }) + " PT" : "—";
export const ptStamp = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) + " PT" : "—";

export function selectionText(c: { market: string; line: number | null; home: string; away: string; player?: string | null }, sel: Side): string {
  if (c.market === "moneyline") return `${sel === "home" ? c.home : c.away} to win`;
  if (c.market === "spread") {
    const L = c.line ?? 0;
    return `${sel === "home" ? c.home : c.away} ${signed(sel === "home" ? L : -L)}`;
  }
  if (c.market === "total") return `${sel === "over" ? "Over" : "Under"} ${c.line} total points`;
  return `${sel === "over" ? "Over" : "Under"} ${c.line} ${STAT[c.market] ?? c.market.replace(/_/g, " ")}`;
}

function marketLabel(c: { kind: string; market: string; market_label?: string | null }) {
  if (c.kind === "prop") return c.market_label ?? STAT[c.market] ?? c.market;
  return c.market === "moneyline" ? "Winner" : c.market === "spread" ? "Spread" : "Total";
}

function projection(c: { kind: string; market: string; model: Record<string, unknown>; home: string; away: string }): string | null {
  const m = c.model as Record<string, number | null>;
  if (c.kind === "prop") return m.mean == null ? null : `${formatProjection(m.mean)} ${STAT[c.market] ?? ""}`.trim();
  if (m.home_score == null || m.away_score == null) return null;
  return `${c.away} ${Math.round(m.away_score)}, ${c.home} ${Math.round(m.home_score)}`;
}

function details(c: { kind: string; model: Record<string, unknown>; context?: Record<string, unknown> | null }): { label: string; value: string }[] {
  const m = c.model as Record<string, unknown>;
  const x = (c.context ?? {}) as Record<string, unknown>;
  const out: { label: string; value: string }[] = [];
  const num = (v: unknown) => (typeof v === "number" ? v : null);
  if (c.kind === "prop") {
    const r = m.range_80 as number[] | undefined;
    if (r) out.push({ label: "Likely range (80%)", value: `${formatProjection(r[0])} to ${formatProjection(r[1])}` });
    if (num(m.projected_minutes) != null) out.push({ label: "Projected minutes", value: String(Math.round(num(m.projected_minutes)!)) });
    if (m.teammates_out) out.push({ label: "Teammates out (model input)", value: String(m.teammates_out) });
    if (x.season_avg != null) out.push({ label: "Season average", value: String(x.season_avg) });
    if (x.last5_avg != null) out.push({ label: "Last 5 average", value: String(x.last5_avg) });
    if (x.last10_avg != null) out.push({ label: "Last 10 average", value: String(x.last10_avg) });
    if (x.last10_over_line) out.push({ label: "Last 10 over this line", value: String(x.last10_over_line) });
    if (x.opp_defense) out.push({ label: "Opponent defense", value: String(x.opp_defense) });
    if (m.model_version) out.push({ label: "Model version", value: String(m.model_version) });
  } else {
    if (num(m.margin) != null) out.push({ label: "Projected margin (home)", value: signed(Math.round(num(m.margin)! * 10) / 10) });
    if (num(m.total) != null) out.push({ label: "Projected total", value: String(Math.round(num(m.total)! * 10) / 10) });
    if (num(m.home_win_prob) != null) out.push({ label: "Home win chance", value: pct(num(m.home_win_prob)) });
  }
  return out;
}

function other(sel: Side): Side {
  return sel === "home" ? "away" : sel === "away" ? "home" : sel === "over" ? "under" : "over";
}

function sourcesFor(items: ResearchItem[], claims: Claim[]): ResearchItem[] {
  const ids = new Set(claims.flatMap((c) => c.cites));
  return items.filter((i) => ids.has(i.id));
}

export function fromRun(c: Candidate, e: Evaluation, items: ResearchItem[], runAt: string, model: string | null): CardData {
  const sel = (e.selection ?? c.model_pick ?? "over") as Side;
  const s = c.sides[sel];
  const o = c.sides[other(sel)];
  return {
    id: c.id, league: c.league, kind: c.kind, title: c.kind === "prop" ? c.player ?? c.game : c.game, game: c.game, start_time: c.start_time,
    market: c.market, marketLabel: marketLabel(c), selectionText: selectionText(c, sel), team: c.team ?? null,
    modelProjection: projection(c), modelProb: s?.model_prob ?? null, otherSideProb: o?.model_prob ?? null, pushProb: s?.push_prob ?? null,
    marketProb: s?.market_prob_novig ?? null, edge: s?.edge ?? null, price: s?.price ?? null, priceBooks: c.price_source.books, priceAt: c.price_source.captured_at,
    line: c.line, modelPick: c.model_pick, modelRank: c.model_rank, agrees: e.selection === c.model_pick, rank: e.rank, quality: e.evidence_quality,
    summary: e.summary, findings: e.research_findings ?? [], evidenceFor: e.evidence_for, evidenceAgainst: e.evidence_against, risks: e.risks,
    modelMissing: e.model_missing, adjustment: e.proposed_adjustment, decidedAt: runAt, geminiModel: model,
    sources: sourcesFor(items, [...e.evidence_for, ...e.evidence_against, ...(e.research_findings ?? [])]), modelDetails: details(c),
  };
}

export function fromPick(p: GeminiPick): CardData {
  return {
    id: p.id, league: p.league, kind: p.kind, title: p.kind === "prop" ? p.player ?? p.game : p.game, game: p.game, start_time: p.start_time,
    market: p.market, marketLabel: marketLabel(p), selectionText: selectionText(p, p.selection), team: p.team ?? null,
    modelProjection: projection(p), modelProb: p.model_prob, otherSideProb: null, pushProb: null, marketProb: p.market_prob, edge: p.edge,
    price: p.price, priceBooks: p.price_books, priceAt: p.price_captured_at, line: p.line, modelPick: p.model_pick, modelRank: p.model_rank,
    agrees: p.agrees_with_model, rank: p.rank, quality: p.evidence_quality, summary: p.summary, findings: p.research_findings ?? [],
    evidenceFor: p.evidence_for, evidenceAgainst: p.evidence_against, risks: p.risks, modelMissing: p.model_missing, adjustment: p.proposed_adjustment,
    sources: p.sources, decidedAt: p.decided_at, geminiModel: p.gemini_model, modelDetails: details({ kind: p.kind, model: p.model }),
    result: p.result, actual: p.actual, final: p.final, units: p.units, versions: p.decision_versions,
  };
}

/** Recommendations from a run for games not yet started, strongest first. */
export function liveRecommendations(run: { candidates: Candidate[]; evaluations: Evaluation[]; research: { items: ResearchItem[] }; run_at: string; gemini_model: string | null }, now: number): CardData[] {
  const cands = new Map(run.candidates.map((c) => [c.id, c]));
  return run.evaluations
    .filter((e) => e.decision === "recommend" && cands.has(e.candidate_id) && Date.parse(cands.get(e.candidate_id)!.start_time) > now)
    .sort((a, b) => (a.rank ?? 99) - (b.rank ?? 99))
    .map((e) => fromRun(cands.get(e.candidate_id)!, e, run.research.items, run.run_at, run.gemini_model));
}

/** Explicit passes and rejections, with Gemini's reason. */
export function liveDeclined(run: { candidates: Candidate[]; evaluations: Evaluation[]; research: { items: ResearchItem[] }; run_at: string; gemini_model: string | null }, now: number): (CardData & { decision: "pass" | "reject" })[] {
  const cands = new Map(run.candidates.map((c) => [c.id, c]));
  return run.evaluations
    .filter((e) => e.decision !== "recommend" && cands.has(e.candidate_id) && Date.parse(cands.get(e.candidate_id)!.start_time) > now)
    .map((e) => ({ ...fromRun(cands.get(e.candidate_id)!, e, run.research.items, run.run_at, run.gemini_model), decision: e.decision as "pass" | "reject" }));
}
