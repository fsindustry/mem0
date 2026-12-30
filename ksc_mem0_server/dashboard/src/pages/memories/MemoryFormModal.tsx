import { useEffect } from "react";
import { Modal, Form, Input, InputNumber, App } from "antd";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { addMemory, type AddRequest } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";

interface Props {
  open: boolean;
  onClose: () => void;
}

const { TextArea } = Input;

/** 新增记忆 Modal:messages(每行一条 role|content)+ user_id/agent_id/run_id + metadata JSON。 */
export default function MemoryFormModal({ open, onClose }: Props) {
  const [form] = Form.useForm();
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);

  useEffect(() => {
    if (open) {
      form.resetFields();
      form.setFieldsValue({ infer: true, top_k: 20 });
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
    messagesText: string;
    user_id?: string;
    agent_id?: string;
    run_id?: string;
    metadataText?: string;
    infer?: boolean;
  }) => {
    // 每行一条,格式 "role|content" 或纯文本(默认 user)
    const lines = values.messagesText
      .split("\n")
      .map((l) => l.trim())
      .filter(Boolean);
    const messages = lines.map((line) => {
      const idx = line.indexOf("|");
      if (idx > 0) {
        return { role: line.slice(0, idx).trim(), content: line.slice(idx + 1).trim() };
      }
      return { role: "user", content: line };
    });
    let metadata: Record<string, unknown> | undefined;
    if (values.metadataText?.trim()) {
      try {
        metadata = JSON.parse(values.metadataText);
      } catch {
        message.error("metadata 不是合法 JSON");
        return;
      }
    }
    mutation.mutate({
      messages,
      user_id: values.user_id,
      agent_id: values.agent_id,
      run_id: values.run_id,
      metadata,
      infer: values.infer ?? true,
    });
  };

  return (
    <Modal
      title="新增记忆"
      open={open}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={mutation.isPending}
      width={640}
    >
      <Form form={form} layout="vertical" onFinish={onFinish}>
        <Form.Item
          label="消息(每行一条,格式 role|content,省略 role 默认 user)"
          name="messagesText"
          rules={[{ required: true, message: "请输入消息" }]}
        >
          <TextArea rows={5} placeholder={"user|今天天气不错\nassistant|是的很适合出行"} />
        </Form.Item>
        <Form.Item label="user_id" name="user_id">
          <Input placeholder="用户 ID" />
        </Form.Item>
        <Form.Item label="agent_id" name="agent_id">
          <Input placeholder="Agent ID(可选)" />
        </Form.Item>
        <Form.Item label="run_id" name="run_id">
          <Input placeholder="Run ID(可选)" />
        </Form.Item>
        <Form.Item label="metadata(JSON,可选)" name="metadataText">
          <TextArea rows={3} placeholder='{"key": "value"}' />
        </Form.Item>
        <Form.Item label="infer(是否 LLM 抽取,true=抽取 false=原文直存)" name="infer">
          <InputNumber style={{ width: 120 }} />
        </Form.Item>
      </Form>
    </Modal>
  );
}
