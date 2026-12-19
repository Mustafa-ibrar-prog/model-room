/**
 * Model Room AI decisions (TEST, Moose 2026-11-30; internal folder name only: the public site never names the AI vendor). Shapes written by modeling/modelroom/gemini (decide.py, grade.py)
 * to the private R2 bucket. The original model numbers, the sportsbook price, the research and Gemini's evaluation are
 * separate fields and are never merged.
 */
export type Side = "home" | "away" | "over" | "under";
export type SideNumbers = { model_prob: number | null; push_prob?: number | null; price: number | null; market_prob_novig: number | null; edge: number | null };
export type Claim = { text: string; cites: string[] };
export type ResearchStatus = "confirmed" | "unconfirmed" | "conflicting" | "reported";

export interface ResearchItem {
  id: string;
  kind: "injury" | "news" | "weather" | string;
  source: string;
  url: string | null;
  published: string | null;
  retrieved: string;
  status: ResearchStatus;
  text: string;
  player?: string;
  team?: string;
}

export interface Candidate {
  id: string;
  league: "nba" | "nfl";
  kind: "game" | "prop";
  game_id: string;
  start_time: string;
  home: string;
  away: string;
  game: string;
  market: "moneyline" | "spread" | "total" | string;
  market_label?: string;
  player?: string;
  player_id?: string;
  team?: string;
  opp?: string;
  injury_status?: string | null;
  line: number | null;
  /** "book": a real sportsbook line. "model_threshold": the model's own threshold, no price (Over = at least the line). "model_only": a game line with no price. */
  line_kind?: "book" | "model_threshold" | "model_only";
  model: Record<string, unknown>;
  sides: Partial<Record<Side, SideNumbers>>;
  context?: Record<string, unknown>;
  price_source: { name: string; kind: string; books: number | null; captured_at: string | null };
  model_pick: Side | null;
  model_rank: number;
}

export interface Evaluation {
  candidate_id: string;
  decision: "recommend" | "pass" | "reject";
  selection: Side | null;
  rank: number | null;
  evidence_quality: "high" | "medium" | "low";
  summary: string;
  /** One sentence for every opportunity, recommended or passed. */
  reason?: string;
  evidence_for: Claim[];
  evidence_against: Claim[];
  research_findings: Claim[];
  risks: string[];
  model_missing: string;
  disagrees_with_model: boolean;
  /** The AI returned nothing for this opportunity: recorded as a pass, never guessed. */
  not_evaluated?: boolean;
  proposed_adjustment: { direction: "higher" | "lower" | "none"; probability: number | null; projection?: number | null; reason: string; validated: false };
}

/** One game's newest AI decision run (modelroom/gemini/decide.py). */
export interface GameRun {
  league: "nba" | "nfl";
  game: { game_id: string; start_time: string; home: string; away: string };
  run_at: string;
  status: string;
  candidates: Candidate[];
  players: Record<string, Record<string, unknown>>;
  research: ResearchItem[];
  evaluations: Evaluation[];
  game_notes: string;
  information_gaps: string[];
  coverage: { opportunities: number; evaluated: number; not_evaluated: number; priced: number; by_market: Record<string, { opportunities: number; evaluated: number; recommended: number }> };
}

export interface Slate {
  league: "nba" | "nfl";
  updated_at: string;
  research_errors?: string[];
  games: Record<string, GameRun>;
}

export interface Ranking {
  updated_at: string; order: string[]; status: string;
  /** Daily cap (2026-12-19): the official Model Picks among current recommendations, and the ones over the cap.
   *  Absent in rankings written before the cap: then every recommendation is shown, as before. */
  selected?: string[]; capped?: string[];
  daily_cap?: { per_league_day: number; from: string; applied_at: string; days: Record<string, { locked: number; selected: number; capped: number }> };
}

export interface GeminiRun {
  league: "nba" | "nfl";
  run_at: string;
  status: string;
  gemini_model: string | null;
  web_search: "on" | "off";
  model_versions: { games?: string; props?: string };
  candidates: Candidate[];
  research: { retrieved_at: string; items: ResearchItem[]; errors: string[]; counts: Record<string, number>; web_search: string };
  evaluations: Evaluation[];
  slate_notes: string;
  information_gaps: string[];
  validator_notes: string[];
}

export type GeminiResult = "win" | "loss" | "push" | "void" | "cancelled" | "pending";

export interface GeminiPick {
  id: string;
  date: string;
  league: "nba" | "nfl";
  game_id: string;
  game: string;
  start_time: string;
  home: string;
  away: string;
  kind: "game" | "prop";
  market: string;
  market_label?: string | null;
  line_kind?: "book" | "model_threshold" | "model_only";
  player?: string | null;
  team?: string | null;
  selection: Side;
  line: number | null;
  price: number | null;
  price_captured_at: string | null;
  price_books: number | null;
  decided_at: string;
  first_recommended_at: string;
  decision_versions: number;
  model_prob: number | null;
  market_prob: number | null;
  edge: number | null;
  model_pick: Side | null;
  model_rank: number;
  agrees_with_model: boolean;
  model: Record<string, unknown>;
  rank: number | null;
  evidence_quality: "high" | "medium" | "low";
  summary: string;
  evidence_for: Claim[];
  evidence_against: Claim[];
  research_findings: Claim[];
  risks: string[];
  model_missing: string;
  proposed_adjustment: Evaluation["proposed_adjustment"] | null;
  sources: ResearchItem[];
  result: GeminiResult;
  actual: number | null;
  final: { home: number; away: number } | null;
  units: number | null;
  clv: number | null;
}

export interface GRecord {
  win: number; loss: number; push: number; void: number; pending: number; cancelled: number; graded: number;
  hit_rate: number | null; ci95: [number, number] | null; expected: number | null; units: number | null; priced: number; roi: number | null;
}

export interface GeminiHistory {
  league: "nba" | "nfl";
  generated_at: string;
  note: string;
  summary: {
    gemini: GRecord; model_same: GRecord; model_rule: GRecord;
    by_market: Record<string, GRecord>; by_confidence: Record<string, GRecord>; by_probability: Record<string, GRecord>; by_agreement: Record<string, GRecord>;
    clv: { n: number; mean: number | null };
    target: { strong: number; acceptable: number; note: string };
  };
  by_date: { date: string; gemini: GRecord; model_same: GRecord; model_rule: GRecord }[];
  picks: GeminiPick[];
  reviews: { date: string; status: string; patterns: string[]; items: { candidate_id: string; assessment: string; what_helped?: string; what_was_missed?: string; wrong_assumption?: string; too_confident?: boolean }[] }[];
}
