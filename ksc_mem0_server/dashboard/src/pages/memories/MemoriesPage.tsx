import { useState } from "react";
import { Button, Form, Input, InputNumber, Radio, Space, Table, Tag, App, Alert } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import ResourceTable from "@/components/ResourceTable";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import MemoryFormModal from "./MemoryFormModal";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import {
  listMemories,
  searchMemories,
  deleteMemory,
  type MemoryItem,
  type SearchMemoryItem,
} from "@/api/memories";
import { useAuthStore } from "@/stores/auth";

export default function MemoriesPage() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [mode, setMode] = useState<"list" | "search">("list");
  const [filters, setFilters] = useState<{ user_id?: string; agent_id?: string; run_id?: string }>(
    {},
  );
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);

  // 检索态
  const [query, setQuery] = useState("");
  const [topK, setTopK] = useState(20);
  const [searchResult, setSearchResult] = useState<SearchMemoryItem[]>([]);
  const [searching, setSearching] = useState(false);

  const [filterForm] = Form.useForm();

  const searchMutation = useMutation({
    mutationFn: (body: { query: string; top_k: number }) =>
      searchMemories({ ...body, ...filters }),
    onMutate: () => setSearching(true),
    onSuccess: (data) => {
      setSearchResult(data.results ?? []);
      if (!data.results?.length) message.info("无检索结果");
    },
    onError: () => message.error("检索失败"),
    onSettled: () => setSearching(false),
  });

  const batchDeleteMutation = useMutation({
    mutationFn: (ids: string[]) => Promise.all(ids.map((id) => deleteMemory(id))),
    onSuccess: () => {
      message.success(`删除 ${selectedIds.length} 条`);
      setSelectedIds([]);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });
    },
    onError: () => message.error("批量删除失败"),
  });

  const columns: ColumnsType<MemoryItem> = [
    {
      title: "memory",
      dataIndex: "memory",
      ellipsis: { showTitle: false },
      width: 320,
      render: (text: string) => (
        <span title={text} style={{ wordBreak: "break-all" }}>
          {text}
        </span>
      ),
    },
    { title: "user_id", dataIndex: "user_id", width: 140 },
    {
      title: "metadata",
      dataIndex: "metadata",
      width: 100,
      render: (m?: object) => (m && Object.keys(m).length ? <Tag>有</Tag> : "-"),
    },
    { title: "created_at", dataIndex: "created_at", width: 180 },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, record: MemoryItem) => (
        <Button type="link" size="small" onClick={() => setDetailId(record.id)}>
          详情
        </Button>
      ),
    },
  ];

  const searchColumns: ColumnsType<SearchMemoryItem> = [
    { title: "memory", dataIndex: "memory", ellipsis: true, width: 320 },
    { title: "user_id", dataIndex: "user_id", width: 140 },
    {
      title: "score",
      dataIndex: "score",
      width: 100,
      render: (s: number) => <Tag color="blue">{s?.toFixed(4)}</Tag>,
    },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, record: SearchMemoryItem) => (
        <Button type="link" size="small" onClick={() => setDetailId(record.id)}>
          详情
        </Button>
      ),
    },
  ];

  const applyFilters = () => {
    const v = filterForm.getFieldsValue();
    setFilters({ user_id: v.user_id, agent_id: v.agent_id, run_id: v.run_id });
  };

  return (
    <PageContainer
      title="记忆管理"
      extra={
        <Space>
          {selectedIds.length > 0 && (
            <ConfirmButton
              title={`确认删除选中的 ${selectedIds.length} 条记忆?`}
              onConfirm={() => batchDeleteMutation.mutate(selectedIds)}
              danger
              loading={batchDeleteMutation.isPending}
            >
              批量删除({selectedIds.length})
            </ConfirmButton>
          )}
          <Button type="primary" onClick={() => setAddOpen(true)}>
            新增记忆
          </Button>
        </Space>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}

      <Form
        form={filterForm}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={applyFilters}
      >
        <Form.Item name="user_id" label="user_id">
          <Input allowClear />
        </Form.Item>
        <Form.Item name="agent_id" label="agent_id">
          <Input allowClear />
        </Form.Item>
        <Form.Item name="run_id" label="run_id">
          <Input allowClear />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit">
            筛选
          </Button>
        </Form.Item>
        <Form.Item label="模式">
          <Radio.Group
            value={mode}
            onChange={(e) => {
              setMode(e.target.value);
              setSelectedIds([]);
            }}
          >
            <Radio.Button value="list">列表</Radio.Button>
            <Radio.Button value="search">检索</Radio.Button>
          </Radio.Group>
        </Form.Item>
      </Form>

      {mode === "list" ? (
        <ResourceTable<MemoryItem>
          queryKey={["memories", filters]}
          queryFn={({ page, pageSize }) =>
            listMemories({ ...filters, page, page_size: pageSize })
          }
          columns={columns}
          rowKey={(r) => r.id}
          rowSelection={{
            selectedRowKeys: selectedIds,
            onChange: (keys: React.Key[]) => setSelectedIds(keys as string[]),
          }}
        />
      ) : (
        <div>
          <Space style={{ marginBottom: 16 }}>
            <Input.TextArea
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="检索 query"
              style={{ width: 400 }}
              rows={1}
            />
            <InputNumber
              value={topK}
              onChange={(v) => setTopK(v ?? 20)}
              min={1}
              max={100}
              addonBefore="top_k"
            />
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
        </div>
      )}

      <MemoryFormModal open={addOpen} onClose={() => setAddOpen(false)} />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}
