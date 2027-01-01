import client from "./client";

export interface SensitiveRule {
  rule_id: string;
  parent_id: string;
  name: string;
  type: string;
  status: number;
  kind: string;
  executable: boolean;
  coverage: string;
  description: string;
}

export async function getSensitiveConfig(): Promise<Record<string, unknown>> {
  const resp = await client.get("/v1/sensitive/config/");
  return resp.data;
}

export async function updateSensitiveConfig(body: { status: number }): Promise<unknown> {
  const resp = await client.put("/v1/sensitive/config/", body);
  return resp.data;
}

export async function listSensitiveRules(): Promise<{
  results: SensitiveRule[];
  [k: string]: unknown;
}> {
  const resp = await client.get("/v1/sensitive/rules/");
  return resp.data;
}

export async function getSensitiveRule(id: string): Promise<unknown> {
  const resp = await client.get(`/v1/sensitive/rules/${id}/`);
  return resp.data;
}

export async function updateSensitiveRules(
  body: Array<{ rule_id: string; status: number }>,
): Promise<unknown> {
  const resp = await client.put("/v1/sensitive/rules/", body);
  return resp.data;
}

export async function reloadSensitiveCache(): Promise<unknown> {
  const resp = await client.post("/v1/sensitive/cache/reload/");
  return resp.data;
}

export async function listSensitiveRecords(params: {
  page: number;
  page_size: number;
  start_date?: string;
  end_date?: string;
  status?: string;
  source?: string;
  rule_id?: string;
}): Promise<{ total: number; page: number; page_size: number; items: unknown[] }> {
  const resp = await client.get("/v1/sensitive/records/", { params });
  return resp.data;
}

export async function getSensitiveRecord(id: string): Promise<unknown> {
  const resp = await client.get(`/v1/sensitive/records/${id}/`);
  return resp.data;
}
