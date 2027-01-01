import { useEffect } from "react";
import { Modal, Form, Input, Select, Switch, Button, Space, App, Divider, Row, Col } from "antd";
import { MinusCircleOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { addMemory, type AddRequest } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";
import { MEMORY_TYPE_OPTIONS } from "@/utils/memoryLabels";

interface Props {
  open: boolean;
  onClose: () => void;
}

const ROLE_OPTIONS = [
  { label: "user", value: "user" },
  { label: "assistant", value: "assistant" },
];

/** 新增记忆 Modal:messages 动态多栏(role+content)+ metadata 动态多栏(key+value)+ infer 开关。 */
export default function MemoryFormModal({ open, onClose }: Props) {
  const [form] = Form.useForm();
  const inferValue = Form.useWatch("infer", form);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);

  useEffect(() => {
    if (open) {
      form.resetFields();
      form.setFieldsValue({
        infer: true,
        messages: [{ role: "user", content: "" }],
        metadata: [],
      });
    }
  }, [open, form]);

  const mutation = useMutation({
    mutationFn: (body: AddRequest) => addMemory(body),
    onSuccess: (data) => {
      message.success(`新增成功,生成 ${data.results?.length ?? 0} 条记忆`);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });
      onClose();
    },
    onError: () => message.error("新增失败"),
  });

  const onFinish = (values: {
    messages?: Array<{ role: string; content: string }>;
    user_id?: string;
    agent_id?: string;
    run_id?: string;
    metadata?: Array<{ key: string; value: string }>;
    infer?: boolean;
    prompt?: string;
    memory_type?: string;
  }) => {
    const messages = (values.messages ?? [])
      .map((m) => ({ role: m.role || "user", content: (m.content ?? "").trim() }))
      .filter((m) => m.content);
    if (!messages.length) {
      message.error("请至少输入一条消息内容");
      return;
    }
    let metadata: Record<string, unknown> | undefined;
    const metaPairs = (values.metadata ?? []).filter((p) => p.key?.trim());
    if (metaPairs.length) {
      metadata = {};
      for (const p of metaPairs) {
        metadata[p.key.trim()] = p.value ?? "";
      }
    }
    mutation.mutate({
      messages,
      user_id: values.user_id,
      agent_id: values.agent_id,
      run_id: values.run_id,
      metadata,
      infer: values.infer ?? true,
      memory_type: values.memory_type,
      // 仅 infer=true 时使用自定义提示词,空则沿用全局策略(后端 req.prompt or custom_instructions or get_fact_prompt)
      prompt: values.infer !== false && values.prompt?.trim() ? values.prompt.trim() : undefined,
    });
  };

  return (
    <Modal
      title="新增记忆"
      open={open}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={mutation.isPending}
      width={720}
    >
      <Form form={form} layout="vertical" onFinish={onFinish}>
        <Row gutter={16}>
          <Col xs={24} sm={8}>
            <Form.Item label="用户ID" name="user_id">
              <Input placeholder="用户 ID" />
            </Form.Item>
          </Col>
          <Col xs={24} sm={8}>
            <Form.Item label="Agent ID" name="agent_id">
              <Input placeholder="Agent ID(可选)" />
            </Form.Item>
          </Col>
          <Col xs={24} sm={8}>
            <Form.Item label="会话ID" name="run_id">
              <Input placeholder="会话 ID(可选)" />
            </Form.Item>
          </Col>
        </Row>
        <Form.Item label="记忆类型" name="memory_type" initialValue="fact">
          <Select options={MEMORY_TYPE_OPTIONS} style={{ width: 200 }} />
        </Form.Item>

        <Divider orientation="left" style={{ marginTop: 8, borderColor: "#1677ff", color: "#1677ff" }}>
          消息(动态多栏)
        </Divider>
        <Form.List name="messages">
          {(fields, { add, remove }) => (
            <>
              {fields.map((field) => (
                <div key={field.key} style={{ display: "flex", alignItems: "flex-start", marginBottom: 8, gap: 8 }}>
                  <Form.Item
                    {...field}
                    name={[field.name, "role"]}
                    rules={[{ required: true, message: "选择 role" }]}
                    style={{ marginBottom: 0, width: 120, flexShrink: 0 }}
                  >
                    <Select options={ROLE_OPTIONS} placeholder="role" />
                  </Form.Item>
                  <Form.Item
                    {...field}
                    name={[field.name, "content"]}
                    rules={[{ required: true, message: "输入内容" }]}
                    style={{ marginBottom: 0, flex: 1, minWidth: 0 }}
                  >
                    <Input.TextArea placeholder="消息内容" autoSize={{ minRows: 2, maxRows: 8 }} />
                  </Form.Item>
                  {fields.length > 1 && (
                    <MinusCircleOutlined style={{ marginTop: 8, flexShrink: 0 }} onClick={() => remove(field.name)} />
                  )}
                </div>
              ))}
              <Button type="dashed" onClick={() => add({ role: "user", content: "" })} icon={<PlusOutlined />} block>
                追加一条消息
              </Button>
            </>
          )}
        </Form.List>

        <Divider orientation="left" style={{ marginTop: 16, borderColor: "#1677ff", color: "#1677ff" }}>
          metadata(动态多栏,可选)
        </Divider>
        <Form.List name="metadata">
          {(fields, { add, remove }) => (
            <>
              {fields.map((field) => (
                <div key={field.key} style={{ display: "flex", alignItems: "flex-start", marginBottom: 8, gap: 8 }}>
                  <Form.Item
                    {...field}
                    name={[field.name, "key"]}
                    rules={[{ required: true, message: "输入 key" }]}
                    style={{ marginBottom: 0, width: 180, flexShrink: 0 }}
                  >
                    <Input placeholder="key" />
                  </Form.Item>
                  <Form.Item
                    {...field}
                    name={[field.name, "value"]}
                    style={{ marginBottom: 0, flex: 1, minWidth: 0 }}
                  >
                    <Input placeholder="value" />
                  </Form.Item>
                  <MinusCircleOutlined style={{ marginTop: 8, flexShrink: 0 }} onClick={() => remove(field.name)} />
                </div>
              ))}
              <Button type="dashed" onClick={() => add({ key: "", value: "" })} icon={<PlusOutlined />} block>
                追加一项 metadata
              </Button>
            </>
          )}
        </Form.List>

        <Divider orientation="left" style={{ marginTop: 16, borderColor: "#1677ff", color: "#1677ff" }}>
          抽取设置
        </Divider>
        <div style={{ marginBottom: 0 }}>
          <Space>
            <span>LLM抽取</span>
            <Form.Item name="infer" valuePropName="checked" noStyle style={{ marginBottom: 0 }}>
              <Switch checkedChildren="开" unCheckedChildren="关" />
            </Form.Item>
          </Space>
        </div>
        {inferValue !== false && (
          <Form.Item
            label="自定义提示词(可选,留空沿用全局策略)"
            name="prompt"
            style={{ marginTop: 16, marginBottom: 0 }}
            tooltip="对应 add 接口的 prompt 参数,单次提取时覆盖全局事实策略"
          >
            <Input.TextArea rows={3} placeholder="输入自定义提取提示词,留空则使用全局策略" />
          </Form.Item>
        )}
      </Form>
    </Modal>
  );
}
