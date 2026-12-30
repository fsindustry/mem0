import client from "./client";

export interface MetricResult {
  metric: {
    __name__?: string;
    model_type?: string;
    model_name?: string;
    traffic_agent_id?: string;
    operation?: string;
    [k: string]: unknown;
  };
  values: Array<[string, string]>;
}

export interface MetricResponse {
  data: { result: MetricResult[] };
  warnings: string[];
  meta: { granularity: string; start: string; end: string };
}

export interface MetricParams {
  start_time: string;
  end_time: string;
  granularity?: string;
  traffic_agent_id?: string;
}

function nowLocal(): string {
  // 默认近 24h,本地时区 "YYYY-MM-DD HH:MM:SS"
  const end = new Date();
  const start = new Date(end.getTime() - 24 * 3600 * 1000);
  return formatLocal(start);
}

function formatLocal(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(
    d.getMinutes(),
  )}:${pad(d.getSeconds())}`;
}

export function defaultRange(): { start_time: string; end_time: string } {
  const end = new Date();
  const start = new Date(end.getTime() - 24 * 3600 * 1000);
  return { start_time: formatLocal(start), end_time: formatLocal(end) };
}

export async function tokenMetricsApi(params: MetricParams): Promise<MetricResponse> {
  const resp = await client.get<MetricResponse>("/v1/metrics/token", { params });
  return resp.data;
}

export async function accessMetricsApi(params: MetricParams): Promise<MetricResponse> {
  const resp = await client.get<MetricResponse>("/v1/metrics/access", { params });
  return resp.data;
}

export async function storageMetricsApi(
  params: { start_time: string; end_time: string; granularity?: string },
): Promise<MetricResponse> {
  const resp = await client.get<MetricResponse>("/v1/metrics/storage", { params });
  return resp.data;
}

export { nowLocal };
