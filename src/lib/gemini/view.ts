import { formatProjection } from "@/lib/format";
import type { Candidate, Claim, Evaluation, GeminiPick, GeminiResult, Ranking, ResearchItem, Side, Slate } from "./types";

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
  /** "book" = a real sportsbook line and price; anything else = model-only, no price. */
  priced: boolean;
  lineKind: string;
  reason: string;
  modelDetails: { label: string; value: string }[];
  result?: GeminiResult;
  actual?: number | null;
  final?: { home: number; away: number } | null;
  units?: number | null;
  versions?: number;
  /** The pick's game, player (props) and chosen side, as the decision recorded them; used to find its exact
   *  Polymarket contract on the homepage (TEST). Display only: nothing here feeds a model, grade or ledger. */
  gameId?: string;
  playerId?: string | null;
  selection?: Side | null;
}

const STAT: Record<string, string> = {
  points: "points", rebounds: "rebounds", assists: "assists", threes: "threes", steals: "steals", blocks: "blocks", pra: "points + rebounds + assists",
  passing_yards: "passing yards", passing_attempts: "pass attempts", passing_completions: "completions", passing_tds: "passing TDs", interceptions: "interceptions",
  rushing_yards: "rushing yards", rushing_attempts: "rushing attempts", receiving_yards: "receiving yards", receptions: "receptions",
  rush_rec_yards: "rushing + receiving yards", anytime_td: "touchdowns", longest_reception: "yards on his longest catch", fantasy_points: "fantasy points",
};
export const MARKET_LABEL: Record<string, string> = {
  moneyline: "Winner", spread: "Spread", total: "Total", points: "Points", rebounds: "Rebounds", assists: "Assists", threes: "Threes", steals: "Steals",
  blocks: "Blocks", pra: "Pts + Reb + Ast", passing_yards: "Passing yards", passing_attempts: "Pass attempts", passing_completions: "Completions",
  passing_tds: "Passing TDs", interceptions: "Interceptions", rushing_yards: "Rushing yards", rushing_attempts: "Rushing attempts",
  receiving_yards: "Receiving yards", receptions: "Receptions", rush_rec_yards: "Rush + rec yards", anytime_td: "Anytime TD",
  longest_reception: "Longest reception", fantasy_points: "Fantasy points",
};
export const pct = (p: number | null | undefined) => (p == null ? "—" : `${Math.round(p * 100)}%`);
export const american = (a: number | null | undefined) => (a == null ? null : a > 0 ? `+${a}` : `${a}`);
const signed = (n: number) => (n > 0 ? `+${n}` : `${n}`);
export const ptTime = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", weekday: "short", hour: "numeric", minute: "2-digit" }) + " PT" : "—";
export const ptStamp = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) + " PT" : "—";

export function selectionText(c: { market: string; line: number | null; home: string; away: string; player?: string | null; line_kind?: string | null }, sel: Side): string {
  if (c.market === "moneyline") return `${sel === "home" ? c.home : c.away} to win`;
  if (c.line_kind === "model_threshold") {
    // the model's own threshold: Over = at least the line, Under = below it (never shown as a sportsbook line)
    const k = c.line ?? 0;
    if (c.market === "anytime_td" && k === 1) return sel === "over" ? "Scores a touchdown" : "No touchdown";
    return sel === "over" ? `${k}+ ${STAT[c.market] ?? c.market.replace(/_/g, " ")}` : `Under ${k} ${STAT[c.market] ?? c.market.replace(/_/g, " ")}`;
  }
  if (c.market === "spread") {
    const L = c.line ?? 0;
    return `${sel === "home" ? c.home : c.away} ${signed(sel === "home" ? L : -L)}`;
  }
  if (c.market === "total") return `${sel === "over" ? "Over" : "Under"} ${c.line} total points`;
  return `${sel === "over" ? "Over" : "Under"} ${c.line} ${STAT[c.market] ?? c.market.replace(/_/g, " ")}`;
}

function marketLabel(c: { kind: string; market: string; market_label?: string | null }) {
  if (c.kind === "prop") return c.market_label ?? MARKET_LABEL[c.market] ?? c.market;
  return MARKET_LABEL[c.market] ?? c.market;
}

function projection(c: { kind: string; market: string; model: Record<string, unknown>; home: string; away: string }): string | null {
  const m = c.model as Record<string, number | null>;
  if (c.kind === "prop") return m.mean == null ? null : `${formatProjection(m.mean)} ${STAT[c.market] ?? ""}`.trim();
  if (m.home_score == null || m.away_score == null) return null;
  return `${c.away} ${Math.round(m.away_score)}, ${c.home} ${Math.round(m.home_score)}`;
}

function details(c: { kind: string; market?: string; model: Record<string, unknown>; context?: Record<string, unknown> | null; player?: Record<string, unknown> | null }): { label: string; value: string }[] {
  const m = { ...(((c.player ?? {}) as Record<string, unknown>).model_inputs as Record<string, unknown> ?? {}), ...(c.model as Record<string, unknown>) };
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
    if (num(m.starter_rate) != null) out.push({ label: "Starts (recent rate)", value: pct(num(m.starter_rate)) });
    const od = (((c.player ?? {}) as Record<string, unknown>).opp_defense ?? {}) as Record<string, string>;
    if (c.market && od[c.market]) out.push({ label: "Opponent defense", value: `${String((c.player as Record<string, unknown>).opp ?? "Opponent")} ${od[c.market]}` });
    else if (x.opp_defense) out.push({ label: "Opponent defense", value: String(x.opp_defense) });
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

export function fromRun(c: Candidate, e: Evaluation, items: ResearchItem[], runAt: string, player?: Record<string, unknown> | null): CardData {
  const sel = (e.selection ?? c.model_pick ?? "over") as Side;
  const s = c.sides[sel];
  const o = c.sides[other(sel)];
  const priced = c.line_kind === "book" || (c.line_kind == null && s?.price != null);
  return {
    id: c.id, league: c.league, kind: c.kind, title: c.kind === "prop" ? c.player ?? c.game : c.game, game: c.game, start_time: c.start_time,
    market: c.market, marketLabel: marketLabel(c), selectionText: selectionText(c, sel), team: c.team ?? null,
    modelProjection: projection(c), modelProb: s?.model_prob ?? null, otherSideProb: o?.model_prob ?? null, pushProb: s?.push_prob ?? null,
    marketProb: s?.market_prob_novig ?? null, edge: s?.edge ?? null, price: priced ? s?.price ?? null : null, priceBooks: c.price_source.books, priceAt: c.price_source.captured_at,
    line: c.line, modelPick: c.model_pick, modelRank: c.model_rank, agrees: e.selection === c.model_pick, rank: e.rank, quality: e.evidence_quality,
    summary: e.summary || e.reason || "", reason: e.reason ?? "", findings: e.research_findings ?? [], evidenceFor: e.evidence_for, evidenceAgainst: e.evidence_against, risks: e.risks,
    modelMissing: e.model_missing, adjustment: e.proposed_adjustment, decidedAt: runAt, priced, lineKind: c.line_kind ?? "book",
    sources: sourcesFor(items, [...e.evidence_for, ...e.evidence_against, ...(e.research_findings ?? [])]), modelDetails: details({ ...c, player }),
    gameId: c.game_id, playerId: c.player_id ?? null, selection: sel,
  };
}

export function fromPick(p: GeminiPick & { context?: Record<string, unknown> | null; player_context?: Record<string, unknown> | null }): CardData {
  const priced = p.line_kind === "book" || (p.line_kind == null && p.price != null);
  return {
    id: p.id, league: p.league, kind: p.kind, title: p.kind === "prop" ? p.player ?? p.game : p.game, game: p.game, start_time: p.start_time,
    market: p.market, marketLabel: marketLabel(p), selectionText: selectionText(p, p.selection), team: p.team ?? null,
    modelProjection: projection(p), modelProb: p.model_prob, otherSideProb: null, pushProb: null, marketProb: p.market_prob, edge: p.edge,
    price: priced ? p.price : null, priceBooks: p.price_books, priceAt: p.price_captured_at, line: p.line, modelPick: p.model_pick, modelRank: p.model_rank,
    agrees: p.agrees_with_model, rank: p.rank, quality: p.evidence_quality, summary: p.summary, reason: "", findings: p.research_findings ?? [],
    evidenceFor: p.evidence_for, evidenceAgainst: p.evidence_against, risks: p.risks, modelMissing: p.model_missing, adjustment: p.proposed_adjustment,
    sources: p.sources, decidedAt: p.decided_at, priced, lineKind: p.line_kind ?? "book",
    modelDetails: details({ kind: p.kind, market: p.market, model: p.model, context: p.context ?? null, player: p.player_context ?? null }),
    result: p.result, actual: p.actual, final: p.final, units: p.units, versions: p.decision_versions,
  };
}

/** Every opportunity the AI decided, for games not yet started, with its card data and decision. */
/** capped: the AI recommended it, but it is outside the day's top picks for its league (daily cap), so it is not an
 *  official Model Pick and is shown as not recommended. */
export interface Decided extends CardData { decision: "recommend" | "pass"; notEvaluated: boolean; globalRank: number | null; capped?: boolean }

export function slateDecisions(slates: (Slate | null)[], ranking: Ranking | null, now: number): Decided[] {
  const order = new Map((ranking?.order ?? []).map((id, i) => [id, i + 1]));
  const kept = ranking?.selected ? new Set(ranking.selected) : null;        // daily cap; absent: show every recommendation
  const out: Decided[] = [];
  for (const sl of slates) {
    for (const g of Object.values(sl?.games ?? {})) {
      if (Date.parse(g.game.start_time) <= now) continue;
      const cands = new Map(g.candidates.map((c) => [c.id, c]));
      for (const e of g.evaluations) {
        const c = cands.get(e.candidate_id);
        if (!c) continue;
        const d = fromRun(c, e, g.research, g.run_at, c.player_id ? g.players?.[c.player_id] ?? null : null);
        const capped = e.decision === "recommend" && kept !== null && !kept.has(c.id);
        const rec = e.decision === "recommend" && !capped;
        out.push({ ...d, decision: rec ? "recommend" : "pass", notEvaluated: Boolean(e.not_evaluated), globalRank: rec ? order.get(c.id) ?? null : null, ...(capped ? { capped: true } : {}) });
      }
    }
  }
  return out;
}

/** The AI's recommendations, strongest first across both leagues (its own cross-slate ranking; unranked ones last, by start). */
export function recommendations(all: Decided[]): Decided[] {
  return all.filter((d) => d.decision === "recommend").sort((a, b) => (a.globalRank ?? 1e6) - (b.globalRank ?? 1e6) || Date.parse(a.start_time) - Date.parse(b.start_time));
}

export type Filters = { league?: "nba" | "nfl"; game?: string; player?: string; market?: string };

export function applyFilters(all: Decided[], f: Filters): Decided[] {
  const q = f.player?.trim().toLowerCase();
  return all.filter((d) =>
    (!f.league || d.league === f.league) &&
    (!f.game || d.id.split("|")[0] === f.game) &&
    (!q || (d.kind === "prop" && d.title.toLowerCase().includes(q))) &&
    (!f.market || (f.market === "props" ? d.kind === "prop" : f.market === "game_lines" ? d.kind === "game" : d.market === f.market)),
  );
}
