import client from "./client";

export interface SceneItem {
  id: string;
  scene_id: string;
  scene_name: string;
  content: string;
  version_id: string;
}

export interface MemboxItem {
  id: string;
  topic: string;
  content: string;
}

export interface DigestSettings {
  memory_range: string;
  schedule_time: unknown;
  digest_version_chain: unknown[];
}

export async function sealDigest(body: {
  owner_type?: string;
  owner_id: string;
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  messages: string[];
  memory_ids?: string[];
}): Promise<{ box_id: string }> {
  const resp = await client.post("/v1/digests/seal", body);
  return resp.data;
}

export async function aggregateDigest(body: {
  owner_type?: string;
  owner_id: string;
}): Promise<{ status: string; owner_type: string; owner_id: string }> {
  const resp = await client.post("/v1/digests/aggregate", body);
  return resp.data;
}

export async function searchScenes(body: {
  query: string;
  owner_type?: string;
  owner_id: string;
  top_k?: number;
}): Promise<{ results: unknown[] }> {
  const resp = await client.post("/v1/digests/scenes/search", body);
  return resp.data;
}

export async function listScenes(params: {
  owner_type?: string;
  owner_id: string;
  top_k?: number;
}): Promise<{ results: SceneItem[] }> {
  const resp = await client.get("/v1/digests/scenes", { params });
  return resp.data;
}

export async function listMemboxes(params: {
  user_id?: string;
  agent_id?: string;
  run_id?: string;
  top_k?: number;
}): Promise<{ results: MemboxItem[] }> {
  const resp = await client.get("/v1/digests/memboxes", { params });
  return resp.data;
}

export async function listFeedback(params: {
  owner_type?: string;
  owner_id: string;
}): Promise<{ results: unknown[] }> {
  const resp = await client.get("/v1/digests/feedback", { params });
  return resp.data;
}

export async function addFeedback(
  body: { content: string },
  params: { owner_type?: string; owner_id: string },
): Promise<{ feedback_id: string }> {
  const resp = await client.post("/v1/digests/feedback", body, { params });
  return resp.data;
}

export async function deleteFeedback(
  feedbackId: string,
  params: { owner_type?: string; owner_id: string },
): Promise<{ message: string }> {
  const resp = await client.delete(`/v1/digests/feedback/${feedbackId}`, { params });
  return resp.data;
}

export async function getDigestSettings(params: {
  owner_type?: string;
  owner_id: string;
}): Promise<DigestSettings> {
  const resp = await client.get("/v1/digests/settings", { params });
  return resp.data;
}

export async function updateDigestSettings(
  body: { owner_type?: string; owner_id: string; memory_range?: string; schedule_time?: unknown },
): Promise<DigestSettings> {
  const resp = await client.put("/v1/digests/settings", body);
  return resp.data;
}

export async function listVersions(params: {
  owner_type?: string;
  owner_id: string;
}): Promise<{ results: Array<{ id: string; content: string }> }> {
  const resp = await client.get("/v1/digests/versions", { params });
  return resp.data;
}
