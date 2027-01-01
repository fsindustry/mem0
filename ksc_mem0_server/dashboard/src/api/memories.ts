import client from "./client";

export interface MemoryItem {
  id: string;
  memory: string;
  hash?: string;
  created_at?: string;
  updated_at?: string;
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  actor_id?: string;
  role?: string;
  attributed_to?: string;
  expiration_date?: string;
  strategy_id?: string;
  strategy_type?: string;
  strategy_name?: string;
  memory_type?: string;
  metadata?: Record<string, unknown>;
}

export interface MemoryListResponse {
  count?: number;
  next?: string | null;
  previous?: string | null;
  results: MemoryItem[];
}

export interface AddRequest {
  messages: Array<{ role: string; content: string; name?: string }> | string;
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  metadata?: Record<string, unknown>;
  infer?: boolean;
  memory_type?: string;
  prompt?: string;
  custom_instructions?: string;
}

export interface SearchRequest {
  query: string;
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  top_k?: number;
  filters?: Record<string, unknown>;
}

export interface SearchMemoryItem extends MemoryItem {
  score: number;
}

export interface ListMemoriesParams {
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  top_k?: number;
  page?: number;
  page_size?: number;
  start_time?: string;
  end_time?: string;
}

// 根路径:memories 模块无 /v1 前缀
export async function listMemories(params: ListMemoriesParams): Promise<MemoryListResponse> {
  const resp = await client.get<MemoryListResponse>("/memories", { params });
  return resp.data;
}

export async function getMemory(id: string): Promise<MemoryItem> {
  const resp = await client.get<MemoryItem>(`/memories/${id}`);
  return resp.data;
}

export async function addMemory(body: AddRequest): Promise<{ results: MemoryItem[] }> {
  const resp = await client.post<{ results: MemoryItem[] }>("/memories", body);
  return resp.data;
}

export async function updateMemory(
  id: string,
  body: { data?: string; metadata?: Record<string, unknown> },
): Promise<unknown> {
  const resp = await client.put(`/memories/${id}`, body);
  return resp.data;
}

export async function deleteMemory(id: string): Promise<unknown> {
  const resp = await client.delete(`/memories/${id}`);
  return resp.data;
}

export async function deleteMemoriesByFilter(
  params: { user_id?: string; agent_id?: string; run_id?: string },
): Promise<unknown> {
  const resp = await client.delete("/memories", { params });
  return resp.data;
}

export async function searchMemories(body: SearchRequest): Promise<{ results: SearchMemoryItem[] }> {
  const resp = await client.post<{ results: SearchMemoryItem[] }>("/search", body);
  return resp.data;
}

export async function getMemoryHistory(id: string): Promise<{ results: unknown[] }> {
  const resp = await client.get<{ results: unknown[] }>(`/memories/${id}/history`);
  return resp.data;
}
