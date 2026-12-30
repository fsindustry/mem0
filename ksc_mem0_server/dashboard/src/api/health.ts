import client from "./client";

export interface HealthStatus {
  status: string;
  product_id: string;
}

export async function getHealth(): Promise<HealthStatus> {
  const resp = await client.get<HealthStatus>("/health");
  return resp.data;
}
