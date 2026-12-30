import { useState } from "react";
import { Button, Table, Tag, Badge, Space, Form, Select, Switch, App, Alert } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import StrategyFormModal from "./StrategyFormModal";
import {
  listStrategies,
  enableStrategy,
  disableStrategy,
  deleteStrategy,
  type Strategy,
} from "@/api/strategies";
import { useAuthStore } from "@/stores/auth";

const statusBadge = (status: number) => {
  if (status === 1) return <Badge status="success" text="启用" />;
  if (status === 0) return <Badge status="default" text="停用" />;
  return <Badge status="error" text="已删除" />;
};

export default function StrategiesPage() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<{ strategy_type?: string; include_deleted?: boolean }>(
    {},
  );
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Strategy | null>(null);
  const [filterForm] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "strategies", filters],
    queryFn: () => listStrategies(filters),
    enabled: !!currentProductId,
  });

  const enableMutation = useMutation({
    mutationFn: (id: string) => enableStrategy(id),
    onSuccess: () => {
      message.success("已启用");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "strategies"] });
    },
    onError: () => message.error("启用失败"),
  });

  const disableMutation = useMutation({
    mutationFn: (id: string) => disableStrategy(id),
    onSuccess: () => {
      message.success("已停用");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "strategies"] });
    },
    onError: () => message.error("停用失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteStrategy(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "strategies"] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<Strategy> = [
    { title: "名称", dataIndex: "name", width: 160 },
    { title: "类型", dataIndex: "strategy_type", width: 100, render: (t) => <Tag>{t}</Tag> },
    { title: "prompt", dataIndex: "prompt", ellipsis: true, width: 240 },
    {
      title: "字段数",
      dataIndex: "fields",
      width: 80,
      render: (f?: unknown[]) => (f?.length ?? 0) || "-",
    },
    { title: "状态", dataIndex: "status", width: 100, render: (s: number) => statusBadge(s) },
    {
      title: "操作",
      width: 200,
      render: (_: unknown, r: Strategy) => (
        <Space size={0}>
          <Button
            type="link"
            size="small"
            onClick={() => {
              setEditing(r);
              setFormOpen(true);
            }}
          >
            编辑
          </Button>
          {r.status === 1 ? (
            <Button type="link" size="small" onClick={() => disableMutation.mutate(r.id)}>
              停用
            </Button>
          ) : (
            <Button type="link" size="small" onClick={() => enableMutation.mutate(r.id)}>
              启用
            </Button>
          )}
          {r.status !== -1 && (
            <ConfirmButton
              title="确认删除该策略?(可勾选级联删除记忆)"
              onConfirm={() => deleteMutation.mutate(r.id)}
              danger
            >
              删除
            </ConfirmButton>
          )}
        </Space>
      ),
    },
  ];

  return (
    <PageContainer
      title="策略配置"
      extra={
        <Button
          type="primary"
          onClick={() => {
            setEditing(null);
            setFormOpen(true);
          }}
        >
          新建策略
        </Button>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Form
        form={filterForm}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={(v) =>
          setFilters({ strategy_type: v.strategy_type, include_deleted: v.include_deleted })
        }
      >
        <Form.Item name="strategy_type" label="类型">
          <Select
            allowClear
            style={{ width: 140 }}
            options={[
              { label: "fact", value: "fact" },
              { label: "profile", value: "profile" },
              { label: "summary", value: "summary" },
              { label: "global", value: "global" },
            ]}
          />
        </Form.Item>
        <Form.Item name="include_deleted" label="含已删除" valuePropName="checked">
          <Switch />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit">
            筛选
          </Button>
        </Form.Item>
      </Form>

      <Table<Strategy>
        rowKey="id"
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />

      <StrategyFormModal
        open={formOpen}
        onClose={() => setFormOpen(false)}
        strategy={editing}
      />
    </PageContainer>
  );
}
