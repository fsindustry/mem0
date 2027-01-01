import client from "./client";

export interface ConfigParam {
  key: string;
  label: string;
  value: unknown;
  type: "bool" | "float" | "int" | "str";
  readonly: boolean;
  source: string;
  group: string;
  description: string;
  overridden: boolean;
  revision?: number | null;
  default?: unknown;
}

export interface ConfigGroup {
  name: string;
  readonly: boolean;
  params: ConfigParam[];
}

export interface ConfigView {
  product_id: string;
  groups: ConfigGroup[];
}

export async function getConfig(): Promise<ConfigView> {
  const resp = await client.get("/v1/config");
  return resp.data;
}

export async function updateConfig(key: string, value: unknown): Promise<{
  key: string;
  value: unknown;
  revision: number;
  source: string;
  cache_refreshed: boolean;
}> {
  const resp = await client.put(`/v1/config/${key}`, { value });
  return resp.data;
}
