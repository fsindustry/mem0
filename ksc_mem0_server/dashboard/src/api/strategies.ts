import client from "./client";

export interface StrategyField {
  field_id: string;
  key: string;
  label: string;
  description?: string;
  weight?: number;
}

export interface Strategy {
  id: string;
  name: string;
  strategy_type: string;
  prompt: string;
  fields: StrategyField[];
  status: number; // 1=ACTIVE, 0=DISABLED, -1=DELETED
}

export interface StrategyType {
  label: string;
  value: string;
  description: string;
  template: string;
}

export interface CreateStrategyBody {
  name: string;
  strategy_type: string;
  prompt: string;
  fields?: StrategyField[];
}

export interface UpdateStrategyBody {
  name?: string;
  prompt?: string;
  fields?: StrategyField[];
}

export async function getStrategyTypes(): Promise<{ results: StrategyType[] }> {
  const resp = await client.get<{ results: StrategyType[] }>("/v1/strategies/types");
  return resp.data;
}

export async function listStrategies(params?: {
  strategy_type?: string;
  include_deleted?: boolean;
}): Promise<{ results: Strategy[] }> {
  const resp = await client.get<{ results: Strategy[] }>("/v1/strategies", { params });
  return resp.data;
}

export async function getStrategy(id: string): Promise<Strategy> {
  const resp = await client.get<Strategy>(`/v1/strategies/${id}`);
  return resp.data;
}

export async function createStrategy(body: CreateStrategyBody): Promise<Strategy> {
  const resp = await client.post<Strategy>("/v1/strategies", body);
  return resp.data;
}

export async function updateStrategy(id: string, body: UpdateStrategyBody): Promise<Strategy> {
  const resp = await client.put<Strategy>(`/v1/strategies/${id}`, body);
  return resp.data;
}

export async function deleteStrategy(
  id: string,
  params?: { delete_memories?: boolean },
): Promise<{ message: string; id: string }> {
  const resp = await client.delete<{ message: string; id: string }>(`/v1/strategies/${id}`, {
    params,
  });
  return resp.data;
}

export async function enableStrategy(id: string): Promise<Strategy> {
  const resp = await client.post<Strategy>(`/v1/strategies/${id}/enable`);
  return resp.data;
}

export async function disableStrategy(id: string): Promise<Strategy> {
  const resp = await client.post<Strategy>(`/v1/strategies/${id}/disable`);
  return resp.data;
}
