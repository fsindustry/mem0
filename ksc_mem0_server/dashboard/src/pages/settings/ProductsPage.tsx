import { useState } from "react";
import { Table, Button, Modal, Form, Input, Drawer, Descriptions, Tag, App } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import JsonBlock from "@/components/JsonBlock";
import { getProducts, registerProduct, getProduct, type Product } from "@/api/products";

const { TextArea } = Input;

export default function ProductsPage() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const { data, isFetching } = useQuery({ queryKey: ["products"], queryFn: getProducts });

  const registerMutation = useMutation({
    mutationFn: (body: { product_id: string; config_overrides?: Record<string, unknown> }) => registerProduct(body),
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
        <Button type="link" size="small" onClick={() => setDetailId(r.product_id)}>详情</Button>
      ),
    },
  ];

  return (
    <PageContainer title="产品管理" extra={<Button type="primary" onClick={() => setAddOpen(true)}>登记产品</Button>}>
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
          <Form.Item label="product_id" name="product_id" rules={[{ required: true, message: "请输入 product_id" }]}>
            <Input />
          </Form.Item>
          <Form.Item label="config_overrides(JSON,可选)" name="configText">
            <TextArea rows={3} placeholder='{"custom_instructions": "..."}' />
          </Form.Item>
        </Form>
      </Modal>
      <ProductDetailDrawer productId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}

function ProductDetailDrawer({ productId, onClose }: { productId: string | null; onClose: () => void }) {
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
