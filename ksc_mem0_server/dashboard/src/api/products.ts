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
