import client from "./client";

export interface StatsUser {
  user_id: string;
  memory_count: number;
  fact_memory_count: number;
  profile_memory_count: number;
  summary_memory_count: number;
  first_memory_at?: string | null;
  last_memory_at?: string | null;
}

export interface StatsResponse {
  total_users: number;
  total_memories: number;
  generated_at: string;
  users: StatsUser[];
}

export async function getStats(): Promise<StatsResponse> {
  const resp = await client.get<StatsResponse>("/v1/stats");
  return resp.data;
}
