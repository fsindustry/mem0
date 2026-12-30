import client from "./client";

export interface SharedSpace {
  space_id?: string;
  id?: string;
  name: string;
  instance_id?: string;
  instance_name?: string;
  extract_enabled?: boolean;
  extract_prompt?: string;
  token_threshold?: number | null;
  [k: string]: unknown;
}

function sid(s: SharedSpace): string {
  return s.space_id ?? s.id ?? "";
}

export async function listSpaces(params: {
  text?: string;
  offset?: number;
  limit?: number;
}): Promise<{ total: number; results: SharedSpace[] }> {
  const resp = await client.get("/v1/shared_spaces", { params });
  return resp.data;
}

export async function createSpace(body: {
  name: string;
  instance_id?: string;
  instance_name?: string;
  extract_enabled?: boolean;
  extract_prompt?: string;
  token_threshold?: number;
}): Promise<SharedSpace> {
  const resp = await client.post("/v1/shared_spaces", body);
  return resp.data;
}

export async function getSpace(id: string): Promise<SharedSpace> {
  const resp = await client.get(`/v1/shared_spaces/${id}`);
  return resp.data;
}

export async function updateSpaceName(id: string, name: string): Promise<SharedSpace> {
  const resp = await client.put(`/v1/shared_spaces/${id}/name`, { name });
  return resp.data;
}

export async function updateSpacePrompt(id: string, extract_prompt: string): Promise<SharedSpace> {
  const resp = await client.put(`/v1/shared_spaces/${id}/prompt`, { extract_prompt });
  return resp.data;
}

export async function updateSpaceEnabled(
  id: string,
  extract_enabled: boolean,
): Promise<SharedSpace> {
  const resp = await client.put(`/v1/shared_spaces/${id}/enabled`, { extract_enabled });
  return resp.data;
}

export async function deleteSpace(id: string): Promise<{ message: string; space_id: string }> {
  const resp = await client.delete(`/v1/shared_spaces/${id}`);
  return resp.data;
}

export async function triggerSpace(id: string): Promise<{ triggered: boolean; space_id: string }> {
  const resp = await client.post(`/v1/shared_spaces/${id}/trigger`);
  return resp.data;
}

export async function addMembers(
  id: string,
  members: Array<{ member_id: string; member_type: string }>,
): Promise<{ added: unknown[] }> {
  const resp = await client.post(`/v1/shared_spaces/${id}/members`, { members });
  return resp.data;
}

export async function removeMembers(
  id: string,
  members: Array<{ member_id: string; member_type: string }>,
): Promise<{ removed: number }> {
  const resp = await client.delete(`/v1/shared_spaces/${id}/members`, { data: { members } });
  return resp.data;
}

export async function listMembers(
  id: string,
  params: { offset?: number; limit?: number },
): Promise<{ total: number; results: unknown[] }> {
  const resp = await client.get(`/v1/shared_spaces/${id}/members`, { params });
  return resp.data;
}

export interface SharedRule {
  rule_id?: string;
  id?: string;
  content: string;
  [k: string]: unknown;
}

export async function listRules(id: string): Promise<{ total: number; results: SharedRule[] }> {
  const resp = await client.get(`/v1/shared_spaces/${id}/rules`);
  return resp.data;
}

export async function createRule(id: string, content: string): Promise<SharedRule> {
  const resp = await client.post(`/v1/shared_spaces/${id}/rules`, { content });
  return resp.data;
}

export async function updateRule(
  id: string,
  ruleId: string,
  content: string,
): Promise<SharedRule> {
  const resp = await client.put(`/v1/shared_spaces/${id}/rules/${ruleId}`, { content });
  return resp.data;
}

export async function deleteRule(
  id: string,
  ruleId: string,
): Promise<{ message: string; rule_id: string }> {
  const resp = await client.delete(`/v1/shared_spaces/${id}/rules/${ruleId}`);
  return resp.data;
}

export async function searchSpaceMemories(
  id: string,
  body: { query: string; top_k?: number },
): Promise<{ results: unknown[] }> {
  const resp = await client.post(`/v1/shared_spaces/${id}/memories/search`, body);
  return resp.data;
}

export async function listSpaceMemories(id: string, topK?: number): Promise<{ results: unknown[] }> {
  const resp = await client.get(`/v1/shared_spaces/${id}/memories`, {
    params: { top_k: topK },
  });
  return resp.data;
}

export { sid };
