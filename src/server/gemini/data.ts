import "server-only";
import { connection } from "next/server";
import { readPrivateJson } from "@/server/markets/propLines";
import type { GeminiHistory, Ranking, Slate } from "@/lib/gemini/types";

/**
 * AI Picks data for the TEST site (Moose 2026-11-30), read server side from the private R2 bucket with the read-only
 * token. Nothing here calls the AI: decisions are made and recorded by the refresh (modeling/modelroom/gemini), so a
 * page view never spends the free quota. Cached briefly; null when unavailable (production, or not configured).
 */
const TTL = 2 * 60 * 1000;
const cache = new Map<string, { at: number; v: unknown }>();

async function cached<T>(key: string): Promise<T | null> {
  await connection();                       // request time: the newest decisions, never a prerendered copy
  const hit = cache.get(key);
  if (hit && Date.now() - hit.at < TTL) return hit.v as T | null;
  const v = await readPrivateJson<T>(key);
  cache.set(key, { at: Date.now(), v });
  return v;
}

export const getSlate = (league: "nba" | "nfl") => cached<Slate>(`v1/gemini/${league}/slate.json`);
export const getRanking = () => cached<Ranking>("v1/gemini/ranking.json");
export const getGeminiHistory = (league: "nba" | "nfl") => cached<GeminiHistory>(`v1/gemini/${league}/history.json`);
