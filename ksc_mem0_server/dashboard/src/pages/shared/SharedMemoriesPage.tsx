import { useState } from "react";
import { Table, Tag, Alert, Empty } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import SpacePicker from "@/components/SpacePicker";
import { listSpaceMemories } from "@/api/sharedSpaces";
import { useAuthStore } from "@/stores/auth";

export default function SharedMemoriesPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [spaceId, setSpaceId] = useState<string | null>(null);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "shared-memories-list", spaceId],
    queryFn: () => listSpaceMemories(spaceId!, 100),
    enabled: !!spaceId,
  });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const columns: ColumnsType<any> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    {
      title: "score",
      dataIndex: "score",
      width: 100,
      render: (s: number) => (s != null ? <Tag color="blue">{s.toFixed(4)}</Tag> : "-"),
    },
  ];

  return (
    <PageContainer title="共享记忆列表">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <SpacePicker value={spaceId} onChange={setSpaceId} />
      <div style={{ marginTop: 16 }}>
        {spaceId ? (
          <Table
            rowKey="id"
            columns={columns}
            dataSource={data?.results ?? []}
            loading={isFetching}
            pagination={{ pageSize: 20, showSizeChanger: true }}
            scroll={{ x: "max-content" }}
            size="middle"
          />
        ) : (
          <Empty description="请先选择共享空间" />
        )}
      </div>
    </PageContainer>
  );
}
