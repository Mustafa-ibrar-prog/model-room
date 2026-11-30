import "server-only";
import { connection } from "next/server";
import { readPrivateJson } from "@/server/markets/propLines";
import type { GeminiHistory, GeminiRun } from "@/lib/gemini/types";

/**
 * Gemini decisions for the TEST site (Moose 2026-11-30), read server side from the private R2 bucket with the read-only
 * token. Nothing here calls Gemini: decisions are made and recorded by the refresh (modeling/modelroom/gemini), so a
 * page view never spends the free quota. Cached briefly; null when unavailable (production, or not configured).
 */
type Pointer = { run: string; sha256: string; run_at: string };
const TTL = 2 * 60 * 1000;
const runs = new Map<string, { at: number; v: GeminiRun | null }>();
const hist = new Map<string, { at: number; v: GeminiHistory | null }>();

export async function getLatestRun(league: "nba" | "nfl"): Promise<GeminiRun | null> {
  await connection();                       // request time: the newest run, never a prerendered one
  const hit = runs.get(league);
  if (hit && Date.now() - hit.at < TTL) return hit.v;
  const p = await readPrivateJson<Pointer>(`v1/gemini/${league}/latest.json`);
  const v = p ? await readPrivateJson<GeminiRun>(p.run, p.sha256) : null;
  runs.set(league, { at: Date.now(), v });
  return v;
}

export async function getGeminiHistory(league: "nba" | "nfl"): Promise<GeminiHistory | null> {
  await connection();
  const hit = hist.get(league);
  if (hit && Date.now() - hit.at < TTL) return hit.v;
  const v = await readPrivateJson<GeminiHistory>(`v1/gemini/${league}/history.json`);
  hist.set(league, { at: Date.now(), v });
  return v;
}
