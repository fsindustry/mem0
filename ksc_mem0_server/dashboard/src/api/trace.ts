import client from "./client";

export interface TraceListBody {
  filters?: {
    time_start?: string;
    time_end?: string;
    exact_id?: string;
    trace_id?: string;
    request_id?: string;
    operation?: string | string[];
    status?: string | string[];
    only_errors?: boolean;
  };
  sort_by?: string;
  sort_order?: string;
  scope_context?: { focus_stage: string };
}

export async function traceTypes(): Promise<unknown> {
  const resp = await client.get("/v1/traces/types/");
  return resp.data;
}

export async function listTraces(
  body: TraceListBody,
  params?: { page?: number; page_size?: number; time_start?: string; time_end?: string },
): Promise<unknown> {
  const resp = await client.post("/v1/traces/", body, { params });
  return resp.data;
}

export async function traceOverview(body: {
  time_start?: string;
  time_end?: string;
  operation?: string;
}): Promise<unknown> {
  const resp = await client.post("/v1/traces/overview/", body);
  return resp.data;
}

export async function getTraceDetail(
  traceId: string,
  params?: {
    focus_stage?: string;
    focus_span?: string;
    span_page?: number;
    span_page_size?: number;
  },
): Promise<unknown> {
  const resp = await client.get(`/v1/traces/${traceId}/`, { params });
  return resp.data;
}
