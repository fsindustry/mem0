import { useState } from "react";
import { Button, Form, Input, InputNumber, Space, Table, Tag, App, Alert } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import { searchMemories, type SearchMemoryItem } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";

export default function MemorySearchPage() {
  const { message } = App.useApp();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<{ user_id?: string; agent_id?: string; run_id?: string }>({});
  const [query, setQuery] = useState("");
  const [topK, setTopK] = useState(20);
  const [searchResult, setSearchResult] = useState<SearchMemoryItem[]>([]);
  const [searching, setSearching] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [filterForm] = Form.useForm();

  const searchMutation = useMutation({
    mutationFn: (body: { query: string; top_k: number }) => searchMemories({ ...body, ...filters }),
    onMutate: () => setSearching(true),
    onSuccess: (data) => {
      setSearchResult(data.results ?? []);
      if (!data.results?.length) message.info("无检索结果");
    },
    onError: () => message.error("检索失败"),
    onSettled: () => setSearching(false),
  });

  const searchColumns: ColumnsType<SearchMemoryItem> = [
    { title: "memory", dataIndex: "memory", ellipsis: true, width: 320 },
    { title: "user_id", dataIndex: "user_id", width: 140 },
    { title: "score", dataIndex: "score", width: 100, render: (s: number) => <Tag color="blue">{s?.toFixed(4)}</Tag> },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, record: SearchMemoryItem) => (
        <Button type="link" size="small" onClick={() => setDetailId(record.id)}>详情</Button>
      ),
    },
  ];

  const applyFilters = () => {
    const v = filterForm.getFieldsValue();
    setFilters({ user_id: v.user_id, agent_id: v.agent_id, run_id: v.run_id });
  };

  return (
    <PageContainer title="记忆检索">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Form form={filterForm} layout="inline" style={{ marginBottom: 16 }} onFinish={applyFilters}>
        <Form.Item name="user_id" label="user_id"><Input allowClear /></Form.Item>
        <Form.Item name="agent_id" label="agent_id"><Input allowClear /></Form.Item>
        <Form.Item name="run_id" label="run_id"><Input allowClear /></Form.Item>
        <Form.Item><Button htmlType="submit">应用筛选</Button></Form.Item>
      </Form>
      <Space style={{ marginBottom: 16 }}>
        <Input.TextArea
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="检索 query"
          style={{ width: 400 }}
          rows={1}
        />
        <InputNumber value={topK} onChange={(v) => setTopK(v ?? 20)} min={1} max={100} addonBefore="top_k" />
        <Button
          type="primary"
          loading={searching}
          disabled={!query.trim()}
          onClick={() => searchMutation.mutate({ query: query.trim(), top_k: topK })}
        >
          检索
        </Button>
      </Space>
      <Table<SearchMemoryItem>
        rowKey="id"
        columns={searchColumns}
        dataSource={searchResult}
        loading={searching}
        pagination={{ pageSize: 10, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}
