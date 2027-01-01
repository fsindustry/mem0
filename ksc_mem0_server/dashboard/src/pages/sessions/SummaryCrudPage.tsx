import { useState } from "react";
import { Button, Input, Table, Tag, Space, Drawer, Modal, Form, App, Alert, Descriptions } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import JsonBlock from "@/components/JsonBlock";
import { getSummary, triggerSummary, type SummaryItem } from "@/api/summary";
import { updateMemory, deleteMemory } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

export default function SummaryCrudPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [userId, setUserId] = useState("");
  const [runId, setRunId] = useState("");
  const [detailId, setDetailId] = useState<string | null>(null);
  const [editItem, setEditItem] = useState<SummaryItem | null>(null);
  const [editForm] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "summary-crud-list", userId, runId],
    queryFn: () => getSummary({ user_id: userId, run_id: runId || undefined, top_k: 100 }),
    enabled: !!userId,
  });
  const list = data?.results ?? [];

  const triggerMutation = useMutation({
    mutationFn: () => triggerSummary({ user_id: userId, run_id: runId, inputs: [] }),
    onSuccess: (d) => message.success(`已触发,event_id=${d.event_id}`),
    onError: () => message.error("触发失败"),
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, body }: { id: string; body: { data?: string } }) => updateMemory(id, body),
    onSuccess: () => {
      message.success("已更新");
      setEditItem(null);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-crud-list", userId, runId] });
    },
    onError: () => message.error("更新失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-crud-list", userId, runId] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<SummaryItem> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "section", dataIndex: "section", width: 120, render: (s) => <Tag>{s}</Tag> },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    {
      title: "操作",
      width: 160,
      render: (_: unknown, r: SummaryItem) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => setDetailId(r.id)}>详情</Button>
          <Button type="link" size="small" onClick={() => { setEditItem(r); editForm.setFieldsValue({ data: r.memory }); }}>编辑</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.id)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <PageContainer
      title="会话摘要"
      extra={
        <Button disabled={!userId || !runId} loading={triggerMutation.isPending} onClick={() => triggerMutation.mutate()}>
          触发摘要
        </Button>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Alert type="info" showIcon message="摘要的编辑/删除复用通用 /memories/{id} 接口" style={{ marginBottom: 16 }} />
      <Space style={{ marginBottom: 16 }}>
        <Input placeholder="user_id" value={userId} onChange={(e) => setUserId(e.target.value)} style={{ width: 220 }} />
        <Input placeholder="run_id" value={runId} onChange={(e) => setRunId(e.target.value)} style={{ width: 220 }} />
      </Space>
      <Table<SummaryItem>
        rowKey="id"
        columns={columns}
        dataSource={list}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />

      <SummaryDetailDrawer items={list} id={detailId} onClose={() => setDetailId(null)} />

      <Modal
        title="编辑摘要"
        open={!!editItem}
        onCancel={() => setEditItem(null)}
        onOk={() => editForm.submit()}
        confirmLoading={updateMutation.isPending}
      >
        <Form
          form={editForm}
          layout="vertical"
          onFinish={(v) => editItem && updateMutation.mutate({ id: editItem.id, body: { data: v.data } })}
        >
          <Form.Item label="memory(data)" name="data" rules={[{ required: true }]}>
            <TextArea rows={4} />
          </Form.Item>
        </Form>
      </Modal>
    </PageContainer>
  );
}

function SummaryDetailDrawer({
  items,
  id,
  onClose,
}: {
  items: SummaryItem[];
  id: string | null;
  onClose: () => void;
}) {
  const item = items.find((i) => i.id === id);
  return (
    <Drawer title="摘要详情" open={!!id} onClose={onClose} width={560}>
      {item && (
        <>
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="id">{item.id}</Descriptions.Item>
            <Descriptions.Item label="section">{item.section}</Descriptions.Item>
            <Descriptions.Item label="memory">{item.memory}</Descriptions.Item>
          </Descriptions>
          {item.metadata ? (
            <div style={{ marginTop: 16 }}>
              <JsonBlock value={item.metadata} label="metadata" defaultOpen />
            </div>
          ) : null}
        </>
      )}
    </Drawer>
  );
}
