import client from "./client";

export interface Paged<T> {
  count?: number;
  next?: string | null;
  previous?: string | null;
  results: T[];
}

export interface SessionMessage {
  role: string;
  content: string;
}

export interface SessionItem {
  id: string;
  user_id?: string;
  run_id?: string;
  content: SessionMessage[];
  status?: string;
  created_at?: string;
}

export interface SessionMemoryFact {
  id: string;
  memory: string;
  memory_type?: string;
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown>;
}

export interface SessionMemory {
  id: string;
  memory: string;
  memory_type?: string;
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown>;
  facts?: SessionMemoryFact[];
}

export interface ListSessionsParams {
  user_id?: string;
  run_id?: string;
  id?: string;
  text?: string;
  starttime?: string;
  endtime?: string;
  page?: number;
  page_size?: number;
}

export async function listSessions(params: ListSessionsParams): Promise<Paged<SessionItem>> {
  const resp = await client.get<Paged<SessionItem>>("/v1/sessions/", { params });
  return resp.data;
}

export async function getSessionMessages(
  dataId: string,
  params: { page: number; page_size: number },
): Promise<Paged<SessionMessage>> {
  const resp = await client.get<Paged<SessionMessage>>(`/v1/sessions/${dataId}/messages/`, {
    params,
  });
  return resp.data;
}

export async function getSessionMemories(
  dataId: string,
  params: { page: number; page_size: number },
): Promise<Paged<SessionMemory>> {
  const resp = await client.get<Paged<SessionMemory>>(`/v1/sessions/${dataId}/memories/`, {
    params,
  });
  return resp.data;
}
