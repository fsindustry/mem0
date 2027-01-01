import { Select } from "antd";
import { useQuery } from "@tanstack/react-query";
import { listSpaces } from "@/api/sharedSpaces";
import { useAuthStore } from "@/stores/auth";

/** 共享空间选择器:顶部从 listSpaces 选 space_id,写本地 state。 */
export default function SpacePicker({
  value,
  onChange,
}: {
  value: string | null;
  onChange: (id: string | null) => void;
}) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "spaces-for-picker"],
    queryFn: () => listSpaces({ limit: 200 }),
    enabled: !!currentProductId,
  });

  return (
    <Select
      style={{ width: 280 }}
      placeholder="先选择共享空间"
      value={value ?? undefined}
      loading={isFetching}
      onChange={(v) => onChange(v ?? null)}
      allowClear
      options={(data?.results ?? []).map((s) => ({
        label: `${s.name}${s.instance_name ? ` (${s.instance_name})` : ""}`,
        value: s.space_id ?? s.id ?? "",
      }))}
    />
  );
}
