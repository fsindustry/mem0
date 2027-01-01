import client from "./client";

export interface SummarySearchResult {
  id: string;
  memory: string;
  section: string;
  score: number;
  metadata: Record<string, unknown>;
}

export interface SummaryItem {
  id: string;
  memory: string;
  section: string;
  metadata: Record<string, unknown>;
}

export async function searchSummary(body: {
  query: string;
  user_id: string;
  run_id?: string;
  top_k?: number;
}): Promise<{ results: SummarySearchResult[] }> {
  const resp = await client.post("/v1/summary/search", body);
  return resp.data;
}

export async function getSummary(params: {
  user_id: string;
  run_id?: string;
  top_k?: number;
}): Promise<{ results: SummaryItem[] }> {
  const resp = await client.get("/v1/summary", { params });
  return resp.data;
}

export async function triggerSummary(body: {
  user_id: string;
  run_id: string;
  inputs: Array<Record<string, unknown>>;
}): Promise<{ event_id: string }> {
  const resp = await client.post("/v1/summary/trigger", body);
  return resp.data;
}

export interface SummarySessionItem {
  user_id: string;
  run_id: string;
  summary_count: number;
  last_updated_at?: string;
}

export async function listSummarySessions(): Promise<{ results: SummarySessionItem[] }> {
  const resp = await client.get("/v1/summary/sessions");
  return resp.data;
}
