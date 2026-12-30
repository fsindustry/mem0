import client from "./client";

export interface ExtractionFailure {
  id?: string;
  failure_id?: string;
  episode_id?: string;
  strategy_id?: string;
  stage?: string;
  error_type?: string;
  error_msg?: string;
  status?: string;
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  observation_date?: string;
  created_at?: string;
  updated_at?: string;
  [key: string]: unknown;
}

export async function listFailures(params?: {
  status?: string;
  limit?: number;
}): Promise<{ results: ExtractionFailure[] }> {
  const resp = await client.get<{ results: ExtractionFailure[] }>("/v1/extraction/failures", {
    params,
  });
  return resp.data;
}

export async function retryFailure(
  id: string,
): Promise<{ message: string; id: string }> {
  const resp = await client.post<{ message: string; id: string }>(
    `/v1/extraction/failures/${id}/retry`,
  );
  return resp.data;
}

export async function deleteFailure(id: string): Promise<{ message: string; id: string }> {
  const resp = await client.delete<{ message: string; id: string }>(
    `/v1/extraction/failures/${id}`,
  );
  return resp.data;
}

export async function deleteFailuresByStatus(status: string): Promise<{ deleted: number }> {
  const resp = await client.delete<{ deleted: number }>("/v1/extraction/failures", {
    params: { status },
  });
  return resp.data;
}

export async function compensate(): Promise<unknown> {
  const resp = await client.post("/v1/extraction/compensate");
  return resp.data;
}
