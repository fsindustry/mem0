import { useState } from "react";
import { Button, Input, InputNumber, Space, Table, Tag, Alert, Empty, App } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import SpacePicker from "@/components/SpacePicker";
import { searchSpaceMemories } from "@/api/sharedSpaces";
import { useAuthStore } from "@/stores/auth";

export default function SharedSearchPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const [spaceId, setSpaceId] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [topK, setTopK] = useState(20);
  const [result, setResult] = useState<unknown[]>([]);
  const [searching, setSearching] = useState(false);

  const searchMutation = useMutation({
    mutationFn: () => searchSpaceMemories(spaceId!, { query, top_k: topK }),
    onMutate: () => setSearching(true),
    onSuccess: (d) => {
      setResult(d.results ?? []);
      if (!d.results?.length) message.info("无检索结果");
    },
    onError: () => message.error("检索失败"),
    onSettled: () => setSearching(false),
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
    <PageContainer title="共享记忆检索">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <SpacePicker value={spaceId} onChange={setSpaceId} />
      <div style={{ marginTop: 16, marginBottom: 16 }}>
        <Space>
          <Input.TextArea
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="检索 query"
            style={{ width: 400 }}
            rows={1}
            disabled={!spaceId}
          />
          <InputNumber value={topK} onChange={(v) => setTopK(v ?? 20)} min={1} max={100} addonBefore="top_k" disabled={!spaceId} />
          <Button
            type="primary"
            loading={searching}
            disabled={!spaceId || !query.trim()}
            onClick={() => searchMutation.mutate()}
          >
            检索
          </Button>
        </Space>
      </div>
      {spaceId ? (
        <Table
          rowKey="id"
          columns={columns}
          dataSource={result}
          loading={searching}
          pagination={{ pageSize: 10, showSizeChanger: true }}
          scroll={{ x: "max-content" }}
          size="middle"
        />
      ) : (
        <Empty description="请先选择共享空间" />
      )}
    </PageContainer>
  );
}
