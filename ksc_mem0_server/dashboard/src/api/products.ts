import client from "./client";

export interface Product {
  product_id: string;
  db_name: string;
  status: string;
}

interface ProductsResponse {
  results: Product[];
}

export async function getProducts(): Promise<Product[]> {
  const resp = await client.get<ProductsResponse>("/v1/products");
  return resp.data.results ?? [];
}

export interface ProductDetail extends Product {
  config_overrides: Record<string, unknown> | null;
}

export async function getProduct(productId: string): Promise<ProductDetail> {
  const resp = await client.get<ProductDetail>(`/v1/products/${productId}`);
  return resp.data;
}

export async function registerProduct(body: {
  product_id: string;
  config_overrides?: Record<string, unknown>;
}): Promise<Product> {
  const resp = await client.post<Product>("/v1/products", body);
  return resp.data;
}
