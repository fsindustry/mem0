import { useState } from "react";
import { Button, Form, Input, Space, App, Alert } from "antd";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import ResourceTable from "@/components/ResourceTable";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import MemoryFormModal from "./MemoryFormModal";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import { listMemories, deleteMemory, type MemoryItem } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";
import type { ColumnsType } from "antd/es/table";
import { Tag } from "antd";

export default function MemoryListPage() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<{ user_id?: string; agent_id?: string; run_id?: string }>({});
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [filterForm] = Form.useForm();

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
        <span title={text} style={{ wordBreak: "break-all" }}>{text}</span>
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
        <Button type="link" size="small" onClick={() => setDetailId(record.id)}>详情</Button>
      ),
    },
  ];

  const applyFilters = () => {
    const v = filterForm.getFieldsValue();
    setFilters({ user_id: v.user_id, agent_id: v.agent_id, run_id: v.run_id });
  };

  return (
    <PageContainer
      title="记忆列表"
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
          <Button type="primary" onClick={() => setAddOpen(true)}>新增记忆</Button>
        </Space>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Form form={filterForm} layout="inline" style={{ marginBottom: 16 }} onFinish={applyFilters}>
        <Form.Item name="user_id" label="user_id"><Input allowClear /></Form.Item>
        <Form.Item name="agent_id" label="agent_id"><Input allowClear /></Form.Item>
        <Form.Item name="run_id" label="run_id"><Input allowClear /></Form.Item>
        <Form.Item><Button type="primary" htmlType="submit">筛选</Button></Form.Item>
      </Form>
      <ResourceTable<MemoryItem>
        queryKey={["memories", filters]}
        queryFn={({ page, pageSize }) => listMemories({ ...filters, page, page_size: pageSize })}
        columns={columns}
        rowKey={(r) => r.id}
        rowSelection={{
          selectedRowKeys: selectedIds,
          onChange: (keys: React.Key[]) => setSelectedIds(keys as string[]),
        }}
      />
      <MemoryFormModal open={addOpen} onClose={() => setAddOpen(false)} />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}
