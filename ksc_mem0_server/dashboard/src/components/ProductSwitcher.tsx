import { Select, Typography } from "antd";
import { useQuery } from "@tanstack/react-query";
import { getProducts, type Product } from "@/api/products";
import { useAuthStore } from "@/stores/auth";

const { Text } = Typography;

/** 顶部全局产品选择器:切换 X-Product-Id,影响所有 per-product 菜单。 */
export default function ProductSwitcher() {
  const { currentProductId, setCurrentProductId } = useAuthStore();
  const { data, isLoading } = useQuery<Product[]>({
    queryKey: ["products"],
    queryFn: getProducts,
  });

  return (
    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <Text type="secondary">产品:</Text>
      <Select
        loading={isLoading}
        style={{ minWidth: 220 }}
        placeholder="选择产品"
        value={currentProductId ?? undefined}
        onChange={(val: string) => setCurrentProductId(val)}
        options={(data ?? []).map((p) => ({
          label: `${p.product_id} (${p.status})`,
          value: p.product_id,
        }))}
        showSearch
        optionFilterProp="label"
      />
    </div>
  );
}
