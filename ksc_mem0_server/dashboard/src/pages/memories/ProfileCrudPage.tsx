import { useState } from "react";
import { Button, Input, Table, Tag, Space, Drawer, Modal, Form, App, Alert, Descriptions } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import JsonBlock from "@/components/JsonBlock";
import { getProfile, triggerProfile } from "@/api/profile";
import { updateMemory, deleteMemory } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

interface ProfileItem {
  id: string;
  memory: string;
  metadata?: Record<string, unknown>;
}

export default function ProfileCrudPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [userId, setUserId] = useState("");
  const [detailId, setDetailId] = useState<string | null>(null);
  const [editItem, setEditItem] = useState<ProfileItem | null>(null);
  const [editForm] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "profile-crud-list", userId],
    queryFn: () => getProfile({ user_id: userId, top_k: 100 }),
    enabled: !!userId,
  });
  const list = ((data as { results?: ProfileItem[] })?.results) ?? [];

  const triggerMutation = useMutation({
    mutationFn: () => triggerProfile({ user_id: userId, inputs: [] }),
    onSuccess: (d) => message.success(`已触发,event_id=${d.event_id}`),
    onError: () => message.error("触发失败"),
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, body }: { id: string; body: { data?: string } }) => updateMemory(id, body),
    onSuccess: () => {
      message.success("已更新");
      setEditItem(null);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-crud-list", userId] });
    },
    onError: () => message.error("更新失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-crud-list", userId] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<ProfileItem> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    {
      title: "category",
      dataIndex: ["metadata", "category"],
      width: 120,
      render: (c) => (c ? <Tag>{c}</Tag> : "-"),
    },
    { title: "created_at", dataIndex: ["metadata", "created_at"], width: 180, ellipsis: true },
    {
      title: "操作",
      width: 160,
      render: (_: unknown, r: ProfileItem) => (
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
      title="用户画像"
      extra={
        <Button disabled={!userId} loading={triggerMutation.isPending} onClick={() => triggerMutation.mutate()}>
          手动触发画像
        </Button>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Alert type="info" showIcon message="画像的编辑/删除复用通用 /memories/{id} 接口" style={{ marginBottom: 16 }} />
      <Input
        placeholder="输入 user_id"
        value={userId}
        onChange={(e) => setUserId(e.target.value)}
        style={{ width: 320, marginBottom: 16 }}
      />
      <Table<ProfileItem>
        rowKey="id"
        columns={columns}
        dataSource={list}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />

      <ProfileDetailDrawer
        items={list}
        id={detailId}
        onClose={() => setDetailId(null)}
      />

      <Modal
        title="编辑画像"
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

function ProfileDetailDrawer({
  items,
  id,
  onClose,
}: {
  items: ProfileItem[];
  id: string | null;
  onClose: () => void;
}) {
  const item = items.find((i) => i.id === id);
  return (
    <Drawer title="画像详情" open={!!id} onClose={onClose} width={560}>
      {item && (
        <>
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="id">{item.id}</Descriptions.Item>
            <Descriptions.Item label="memory">{item.memory}</Descriptions.Item>
          </Descriptions>
          <div style={{ marginTop: 16 }}>
            <JsonBlock value={item.metadata} label="metadata" defaultOpen />
          </div>
        </>
      )}
    </Drawer>
  );
}
