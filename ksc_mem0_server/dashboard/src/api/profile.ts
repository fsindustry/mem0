import client from "./client";

export interface ProfileSearchResult {
  id: string;
  memory: string;
  score: number;
  metadata: Record<string, unknown>;
}

export async function searchProfile(body: {
  query: string;
  user_id: string;
  strategy_id?: string;
  top_k?: number;
}): Promise<{ results: ProfileSearchResult[] }> {
  const resp = await client.post("/v1/profile/search", body);
  return resp.data;
}

export async function getProfile(params: {
  user_id: string;
  strategy_id?: string;
  category?: string;
  top_k?: number;
  fuzzy?: boolean;
  page?: number;
  page_size?: number;
  summary_only?: boolean;
  brief?: boolean;
}): Promise<unknown> {
  const resp = await client.get("/v1/profile", { params });
  return resp.data;
}

export async function triggerProfile(body: {
  user_id: string;
  strategy_id?: string;
  inputs: Array<Record<string, unknown>>;
}): Promise<{ event_id: string }> {
  const resp = await client.post("/v1/profile/trigger", body);
  return resp.data;
}

export interface ProfileUserItem {
  user_id: string;
  profile_count: number;
  last_updated_at?: string;
}

export async function listProfileUsers(): Promise<{ results: ProfileUserItem[] }> {
  const resp = await client.get("/v1/profile/users");
  return resp.data;
}
