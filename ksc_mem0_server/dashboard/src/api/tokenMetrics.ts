import client from "./client";

export interface TimeRangeRequest {
  range?: string;
  start?: string;
  end?: string;
  timezone?: string;
}

export interface MetricsFilter extends TimeRangeRequest {
  tag?: string[];
  call_kind?: string[];
  model?: string[];
  traffic_agent_id?: string[];
}

export interface TrendRequest extends MetricsFilter {
  bucket?: string;
}

export interface CallsRequest extends MetricsFilter {
  page?: number;
  page_size?: number;
  order?: string;
}

export interface SummaryResponse {
  range: { start: string; end: string };
  chat: {
    cache_hit_tokens: number;
    cache_miss_tokens: number;
    output_tokens: number;
    call_count: number;
  };
  embedding: { input_tokens: number; call_count: number };
  rerank: { input_tokens: number; missing_count: number; call_count: number };
  totals: { call_count: number; error_count: number; missing_count: number };
}

export async function tokenSummary(body: MetricsFilter): Promise<SummaryResponse> {
  const resp = await client.post<SummaryResponse>("/v1/token-metrics/summary", body);
  return resp.data;
}

export async function tokenTrend(
  body: TrendRequest,
): Promise<{ bucket: string; points: Array<Record<string, unknown>> }> {
  const resp = await client.post("/v1/token-metrics/trend", body);
  return resp.data;
}

export async function tokenRateLimits(
  body: MetricsFilter,
): Promise<{ rpm: unknown[]; tpm: unknown[]; range: { start: string; end: string } }> {
  const resp = await client.post("/v1/token-metrics/rate-limits", body);
  return resp.data;
}

export async function tokenCalls(
  body: CallsRequest,
): Promise<{ total: number; page: number; page_size: number; items: unknown[] }> {
  const resp = await client.post("/v1/token-metrics/calls", body);
  return resp.data;
}

export async function getCall(
  requestId: string,
  params?: { timezone?: string },
): Promise<unknown> {
  const resp = await client.get(`/v1/token-metrics/calls/${requestId}`, { params });
  return resp.data;
}

export async function tokenSelfCheck(): Promise<{ enabled: boolean; [k: string]: unknown }> {
  const resp = await client.get("/v1/token-metrics/self-check");
  return resp.data;
}
