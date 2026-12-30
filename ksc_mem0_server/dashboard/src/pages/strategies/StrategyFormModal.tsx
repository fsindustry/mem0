import { useEffect } from "react";
import { Modal, Form, Input, Select, Button, Space, App } from "antd";
import { MinusCircleOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  createStrategy,
  updateStrategy,
  type Strategy,
  type StrategyField,
  type CreateStrategyBody,
  type UpdateStrategyBody,
} from "@/api/strategies";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

interface Props {
  open: boolean;
  onClose: () => void;
  /** 编辑时传入,新建为 null */
  strategy?: Strategy | null;
}

export default function StrategyFormModal({ open, onClose, strategy }: Props) {
  const [form] = Form.useForm();
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const isEdit = !!strategy;

  useEffect(() => {
    if (open) {
      if (strategy) {
        form.setFieldsValue({
          name: strategy.name,
          strategy_type: strategy.strategy_type,
          prompt: strategy.prompt,
          fields: strategy.fields?.length
            ? strategy.fields
            : [{ field_id: "", key: "", label: "", description: "", weight: 1 }],
        });
      } else {
        form.resetFields();
        form.setFieldsValue({ fields: [] });
      }
    }
  }, [open, strategy, form]);

  const mutation = useMutation({
    mutationFn: (body: CreateStrategyBody | UpdateStrategyBody) =>
      isEdit
        ? updateStrategy(strategy!.id, body as UpdateStrategyBody)
        : createStrategy(body as CreateStrategyBody),
    onSuccess: () => {
      message.success(isEdit ? "更新成功" : "创建成功");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "strategies"] });
      onClose();
    },
    onError: () => message.error(isEdit ? "更新失败" : "创建失败"),
  });

  const onFinish = (values: {
    name: string;
    strategy_type: string;
    prompt: string;
    fields?: StrategyField[];
  }) => {
    // 过滤空 key 的 field
    const fields = (values.fields ?? [])
      .filter((f) => f.key?.trim())
      .map((f) => ({
        field_id: f.field_id || "",
        key: f.key.trim(),
        label: f.label?.trim() || f.key.trim(),
        description: f.description?.trim() || "",
        weight: Number(f.weight) || 1,
      }));
    if (isEdit) {
      mutation.mutate({ name: values.name, prompt: values.prompt, fields });
    } else {
      mutation.mutate({
        name: values.name,
        strategy_type: values.strategy_type,
        prompt: values.prompt,
        fields,
      });
    }
  };

  return (
    <Modal
      title={isEdit ? "编辑策略" : "新建策略"}
      open={open}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={mutation.isPending}
      width={720}
    >
      <Form form={form} layout="vertical" onFinish={onFinish}>
        <Form.Item
          label="策略名"
          name="name"
          rules={[{ required: true, message: "请输入策略名" }]}
        >
          <Input />
        </Form.Item>
        <Form.Item
          label="策略类型"
          name="strategy_type"
          rules={[{ required: !isEdit, message: "请选择类型" }]}
        >
          <Select
            disabled={isEdit}
            options={[
              { label: "fact(事实)", value: "fact" },
              { label: "profile(画像)", value: "profile" },
              { label: "summary(摘要)", value: "summary" },
              { label: "global(全局)", value: "global" },
            ]}
          />
        </Form.Item>
        <Form.Item
          label="prompt"
          name="prompt"
          rules={[{ required: true, message: "请输入 prompt" }]}
        >
          <TextArea rows={4} />
        </Form.Item>

        <Form.Item label="相关性字段(仅 fact 策略,写时 AI 打分)">
          <Form.List name="fields">
            {(fields, { add, remove }) => (
              <>
                {fields.map(({ key, name: fname, ...restField }) => (
                  <Space key={key} style={{ display: "flex", marginBottom: 8 }} align="baseline">
                    <Form.Item
                      {...restField}
                      name={[fname, "key"]}
                      style={{ marginBottom: 0 }}
                      rules={[{ required: false }]}
                    >
                      <Input placeholder="key" style={{ width: 120 }} />
                    </Form.Item>
                    <Form.Item {...restField} name={[fname, "label"]} style={{ marginBottom: 0 }}>
                      <Input placeholder="label" style={{ width: 120 }} />
                    </Form.Item>
                    <Form.Item
                      {...restField}
                      name={[fname, "description"]}
                      style={{ marginBottom: 0 }}
                    >
                      <Input placeholder="description" style={{ width: 180 }} />
                    </Form.Item>
                    <Form.Item
                      {...restField}
                      name={[fname, "weight"]}
                      style={{ marginBottom: 0 }}
                    >
                      <Input placeholder="weight" type="number" style={{ width: 80 }} />
                    </Form.Item>
                    <MinusCircleOutlined onClick={() => remove(fname)} />
                  </Space>
                ))}
                <Button type="dashed" onClick={() => add({})} icon={<PlusOutlined />}>
                  添加字段
                </Button>
              </>
            )}
          </Form.List>
        </Form.Item>
      </Form>
    </Modal>
  );
}
