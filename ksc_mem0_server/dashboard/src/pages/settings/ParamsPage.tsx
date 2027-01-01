import { Card, Table, Tag, Switch, InputNumber, Input, Select, Space, App, Descriptions } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import { getConfig, updateConfig, type ConfigParam } from "@/api/config";
import { useAuthStore } from "@/stores/auth";

export default function ParamsPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "config"],
    queryFn: getConfig,
    enabled: !!currentProductId,
  });

  const updateMutation = useMutation({
    mutationFn: ({ key, value }: { key: string; value: unknown }) => updateConfig(key, value),
    onSuccess: () => {
      message.success("已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "config"] });
    },
    onError: () => message.error("更新失败"),
  });

  const renderEditor = (p: ConfigParam) => {
    if (p.readonly) {
      return <span style={{ color: "rgba(255,255,255,0.65)" }}>{String(p.value)}</span>;
    }
    if (p.type === "bool") {
      return (
        <Switch
          checked={!!p.value}
          loading={updateMutation.isPending}
          onChange={(c) => updateMutation.mutate({ key: p.key, value: c })}
        />
      );
    }
    if (p.type === "float") {
      return (
        <InputNumber
          value={p.value as number}
          disabled={updateMutation.isPending}
          onChange={(v) => v != null && updateMutation.mutate({ key: p.key, value: v })}
          style={{ width: 140 }}
        />
      );
    }
    // str:枚举(语义判断 anchor/curve)用 Select,其余 Input
    if (p.key === "retrieval_time_anchor") {
      return (
        <Select
          value={p.value as string}
          disabled={updateMutation.isPending}
          onChange={(v) => updateMutation.mutate({ key: p.key, value: v })}
          style={{ width: 160 }}
          options={[
            { label: "updated", value: "updated" },
            { label: "created", value: "created" },
            { label: "accessed", value: "accessed" },
          ]}
        />
      );
    }
    if (p.key === "retrieval_decay_curve") {
      return (
        <Select
          value={p.value as string}
          disabled={updateMutation.isPending}
          onChange={(v) => updateMutation.mutate({ key: p.key, value: v })}
          style={{ width: 160 }}
          options={[
            { label: "exponential", value: "exponential" },
            { label: "power", value: "power" },
          ]}
        />
      );
    }
    return (
      <Input
        value={p.value as string}
        disabled={updateMutation.isPending}
        onPressEnter={(e) => updateMutation.mutate({ key: p.key, value: (e.target as HTMLInputElement).value })}
        style={{ width: 200 }}
      />
    );
  };

  const columns: ColumnsType<ConfigParam> = [
    { title: "参数", dataIndex: "label", width: 180, ellipsis: true },
    {
      title: "当前值",
      dataIndex: "value",
      width: 240,
      render: (_: unknown, r: ConfigParam) => renderEditor(r),
    },
    { title: "类型", dataIndex: "type", width: 80, render: (t) => <Tag>{t}</Tag> },
    { title: "默认值", dataIndex: "default", width: 120, render: (v) => String(v) },
    {
      title: "状态",
      width: 120,
      render: (_: unknown, r: ConfigParam) =>
        r.readonly ? (
          <Tag>只读(env)</Tag>
        ) : r.overridden ? (
          <Tag color="orange">已修改</Tag>
        ) : (
          <Tag color="green">默认</Tag>
        ),
    },
    { title: "说明", dataIndex: "description", ellipsis: true },
  ];

  return (
    <PageContainer title="参数组">
      {!currentProductId && (
        <Descriptions column={1} size="small">
          <Descriptions.Item label="提示">请先在顶部选择产品</Descriptions.Item>
        </Descriptions>
      )}
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        {data?.groups.map((g) => (
          <Card
            key={g.name}
            title={
              <Space>
                <span>{g.name}</span>
                {g.readonly ? <Tag>只读 · 启动配置</Tag> : <Tag color="blue">可热修改</Tag>}
              </Space>
            }
            loading={isFetching}
          >
            <Table<ConfigParam>
              rowKey="key"
              columns={columns}
              dataSource={g.params}
              pagination={false}
              scroll={{ x: "max-content" }}
              size="small"
            />
          </Card>
        ))}
      </Space>
    </PageContainer>
  );
}
