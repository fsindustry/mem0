import { useState } from "react";
import { Button, Form, Input, Tag, Alert } from "antd";
import type { ColumnsType } from "antd/es/table";
import ResourceTable from "@/components/ResourceTable";
import PageContainer from "@/components/PageContainer";
import SessionDetailDrawer from "./SessionDetailDrawer";
import { listSessions, type SessionItem } from "@/api/sessions";
import { useAuthStore } from "@/stores/auth";

export default function SessionsPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<{
    user_id?: string;
    run_id?: string;
    text?: string;
  }>({});
  const [detailId, setDetailId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const columns: ColumnsType<SessionItem> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "user_id", dataIndex: "user_id", width: 140 },
    { title: "run_id", dataIndex: "run_id", width: 140 },
    {
      title: "content(摘要)",
      dataIndex: "content",
      ellipsis: true,
      render: (msgs?: Array<{ role: string; content: string }>) =>
        msgs?.map((m, i) => <Tag key={i}>{m.role}: {m.content}</Tag>) ?? "-",
    },
    { title: "status", dataIndex: "status", width: 100 },
    { title: "created_at", dataIndex: "created_at", width: 180 },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: SessionItem) => (
        <Button type="link" size="small" onClick={() => setDetailId(r.id)}>
          查看
        </Button>
      ),
    },
  ];

  return (
    <PageContainer title="会话回溯">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Form
        form={form}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={(v) =>
          setFilters({ user_id: v.user_id, run_id: v.run_id, text: v.text })
        }
      >
        <Form.Item name="user_id" label="user_id">
          <Input allowClear />
        </Form.Item>
        <Form.Item name="run_id" label="run_id">
          <Input allowClear />
        </Form.Item>
        <Form.Item name="text" label="正文">
          <Input allowClear placeholder="消息正文模糊" />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit">
            筛选
          </Button>
        </Form.Item>
      </Form>

      <ResourceTable<SessionItem>
        queryKey={["sessions", filters]}
        queryFn={({ page, pageSize }) =>
          listSessions({ ...filters, page, page_size: pageSize })
        }
        columns={columns}
        rowKey={(r) => r.id}
      />

      <SessionDetailDrawer dataId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}
