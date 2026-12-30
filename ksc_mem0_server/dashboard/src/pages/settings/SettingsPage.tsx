import { useState } from "react";
import {
  Tabs,
  Table,
  Button,
  Modal,
  Form,
  Input,
  Drawer,
  Descriptions,
  Tag,
  Space,
  App,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import JsonBlock from "@/components/JsonBlock";
import { getProducts, registerProduct, getProduct, type Product } from "@/api/products";
import {
  listFailures,
  retryFailure,
  deleteFailure,
  deleteFailuresByStatus,
  compensate,
  type ExtractionFailure,
} from "@/api/extraction";
import { getHealth } from "@/api/health";

const { TextArea } = Input;

export default function SettingsPage() {
  return (
    <PageContainer title="系统设置">
      <Tabs
        items={[
          { key: "products", label: "产品管理", children: <ProductsTab /> },
          { key: "extraction", label: "抽取补偿", children: <ExtractionTab /> },
          { key: "health", label: "健康", children: <HealthTab /> },
        ]}
      />
    </PageContainer>
  );
}

function ProductsTab() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: ["products"],
    queryFn: getProducts,
  });

  const registerMutation = useMutation({
    mutationFn: (body: { product_id: string; config_overrides?: Record<string, unknown> }) =>
      registerProduct(body),
    onSuccess: () => {
      message.success("登记成功");
      queryClient.invalidateQueries({ queryKey: ["products"] });
      setAddOpen(false);
      form.resetFields();
    },
    onError: () => message.error("登记失败(可能已存在)"),
  });

  const columns: ColumnsType<Product> = [
    { title: "product_id", dataIndex: "product_id", width: 200 },
    { title: "db_name", dataIndex: "db_name", width: 200 },
    { title: "status", dataIndex: "status", width: 100, render: (s) => <Tag color="blue">{s}</Tag> },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: Product) => (
        <Button type="link" size="small" onClick={() => setDetailId(r.product_id)}>
          详情
        </Button>
      ),
    },
  ];

  return (
    <div>
      <Button type="primary" style={{ marginBottom: 16 }} onClick={() => setAddOpen(true)}>
        登记产品
      </Button>
      <Table<Product>
        rowKey="product_id"
        columns={columns}
        dataSource={data ?? []}
        loading={isFetching}
        pagination={false}
      />

      <Modal
        title="登记产品"
        open={addOpen}
        onCancel={() => setAddOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={registerMutation.isPending}
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={(v) => {
            let config_overrides: Record<string, unknown> | undefined;
            if (v.configText?.trim()) {
              try {
                config_overrides = JSON.parse(v.configText);
              } catch {
                message.error("config_overrides 不是合法 JSON");
                return;
              }
            }
            registerMutation.mutate({ product_id: v.product_id, config_overrides });
          }}
        >
          <Form.Item
            label="product_id"
            name="product_id"
            rules={[{ required: true, message: "请输入 product_id" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item label="config_overrides(JSON,可选)" name="configText">
            <TextArea rows={3} placeholder='{"custom_instructions": "..."}' />
          </Form.Item>
        </Form>
      </Modal>

      <ProductDetailDrawer productId={detailId} onClose={() => setDetailId(null)} />
    </div>
  );
}

function ProductDetailDrawer({
  productId,
  onClose,
}: {
  productId: string | null;
  onClose: () => void;
}) {
  const { data, isFetching } = useQuery({
    queryKey: ["product", productId],
    queryFn: () => getProduct(productId!),
    enabled: !!productId,
  });
  return (
    <Drawer title="产品详情" open={!!productId} onClose={onClose} width={560} loading={isFetching}>
      {data && (
        <>
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="product_id">{data.product_id}</Descriptions.Item>
            <Descriptions.Item label="db_name">{data.db_name}</Descriptions.Item>
            <Descriptions.Item label="status">{data.status}</Descriptions.Item>
          </Descriptions>
          {data.config_overrides && (
            <div style={{ marginTop: 16 }}>
              <JsonBlock value={data.config_overrides} label="config_overrides" defaultOpen />
            </div>
          )}
        </>
      )}
    </Drawer>
  );
}

function ExtractionTab() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState<string | undefined>(undefined);

  const { data, isFetching } = useQuery({
    queryKey: ["extraction-failures", statusFilter],
    queryFn: () => listFailures({ status: statusFilter, limit: 200 }),
  });

  const retryMutation = useMutation({
    mutationFn: (id: string) => retryFailure(id),
    onSuccess: () => {
      message.success("已重置为 PENDING");
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("重试失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteFailure(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("删除失败"),
  });

  const batchDeleteMutation = useMutation({
    mutationFn: (status: string) => deleteFailuresByStatus(status),
    onSuccess: (d) => {
      message.success(`清理 ${d.deleted} 条`);
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("批量清理失败"),
  });

  const compensateMutation = useMutation({
    mutationFn: () => compensate(),
    onSuccess: () => message.success("补偿扫描已触发"),
    onError: () => message.error("触发失败"),
  });

  const columns: ColumnsType<ExtractionFailure> = [
    { title: "id", dataIndex: "failure_id", width: 180, ellipsis: true },
    { title: "episode_id", dataIndex: "episode_id", width: 180, ellipsis: true },
    { title: "strategy_id", dataIndex: "strategy_id", width: 140, ellipsis: true },
    { title: "stage", dataIndex: "stage", width: 100 },
    { title: "status", dataIndex: "status", width: 100, render: (s) => <Tag>{s}</Tag> },
    { title: "error_msg", dataIndex: "error_msg", ellipsis: true, width: 240 },
    {
      title: "操作",
      width: 140,
      render: (_: unknown, r: ExtractionFailure) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => retryMutation.mutate(r.failure_id!)}>
            重试
          </Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.failure_id!)} danger>
            删除
          </ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Input
          placeholder="按 status 筛选"
          value={statusFilter ?? ""}
          onChange={(e) => setStatusFilter(e.target.value || undefined)}
          style={{ width: 160 }}
        />
        <ConfirmButton
          title="确认清理该状态的所有终态失败记录?"
          onConfirm={() => statusFilter && batchDeleteMutation.mutate(statusFilter)}
          type="default"
        >
          批量清理(按状态)
        </ConfirmButton>
        <Button onClick={() => compensateMutation.mutate()} loading={compensateMutation.isPending}>
          执行补偿扫描
        </Button>
      </Space>
      <Table<ExtractionFailure>
        rowKey="failure_id"
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />
    </div>
  );
}

function HealthTab() {
  const { data, isFetching } = useQuery({
    queryKey: ["health"],
    queryFn: getHealth,
    refetchInterval: 10000,
  });
  if (isFetching) return <span>加载中...</span>;
  return (
    <Descriptions column={1} bordered size="small">
      <Descriptions.Item label="status">
        {data ? <Tag color="success">{data.status}</Tag> : "-"}
      </Descriptions.Item>
      <Descriptions.Item label="product_id">{data?.product_id ?? "-"}</Descriptions.Item>
    </Descriptions>
  );
}
