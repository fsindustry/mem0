import { Drawer, Descriptions, Tabs, Form, Input, Button, Tag, App } from "antd";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  getMemory,
  getMemoryHistory,
  updateMemory,
  deleteMemory,
  type MemoryItem,
} from "@/api/memories";
import JsonBlock from "@/components/JsonBlock";
import ConfirmButton from "@/components/ConfirmButton";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

interface Props {
  memoryId: string | null;
  onClose: () => void;
}

export default function MemoryDetailDrawer({ memoryId, onClose }: Props) {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [editForm] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "memory", memoryId],
    queryFn: () => getMemory(memoryId!),
    enabled: !!memoryId,
  });

  const updateMutation = useMutation({
    mutationFn: (body: { data?: string; metadata?: Record<string, unknown> }) =>
      updateMemory(memoryId!, body),
    onSuccess: () => {
      message.success("更新成功");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memory", memoryId] });
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });
    },
    onError: () => message.error("更新失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: () => deleteMemory(memoryId!),
    onSuccess: () => {
      message.success("删除成功");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });
      onClose();
    },
    onError: () => message.error("删除失败"),
  });

  const onEditSubmit = (values: { data?: string; metadataText?: string }) => {
    let metadata: Record<string, unknown> | undefined;
    if (values.metadataText?.trim()) {
      try {
        metadata = JSON.parse(values.metadataText);
      } catch {
        message.error("metadata 不是合法 JSON");
        return;
      }
    }
    updateMutation.mutate({ data: values.data, metadata });
  };

  // 切到编辑 Tab 时填充表单
  const onTabChange = (key: string) => {
    if (key === "edit" && data) {
      editForm.setFieldsValue({
        data: data.memory,
        metadataText: data.metadata ? JSON.stringify(data.metadata, null, 2) : "",
      });
    }
  };

  return (
    <Drawer
      title={`记忆详情 ${memoryId ?? ""}`}
      open={!!memoryId}
      onClose={onClose}
      width={640}
      loading={isFetching}
      extra={
        <ConfirmButton
          title="确认删除该记忆?"
          onConfirm={() => deleteMutation.mutate()}
          danger
          loading={deleteMutation.isPending}
        >
          删除
        </ConfirmButton>
      }
    >
      {data && (
        <Tabs
          defaultActiveKey="info"
          onChange={onTabChange}
          items={[
            {
              key: "info",
              label: "详情",
              children: (
                <>
                  <Descriptions column={1} bordered size="small">
                    <Descriptions.Item label="id">{data.id}</Descriptions.Item>
                    <Descriptions.Item label="memory">{data.memory}</Descriptions.Item>
                    {data.user_id && (
                      <Descriptions.Item label="user_id">{data.user_id}</Descriptions.Item>
                    )}
                    {data.agent_id && (
                      <Descriptions.Item label="agent_id">{data.agent_id}</Descriptions.Item>
                    )}
                    {data.run_id && (
                      <Descriptions.Item label="run_id">{data.run_id}</Descriptions.Item>
                    )}
                    {data.created_at && (
                      <Descriptions.Item label="created_at">{data.created_at}</Descriptions.Item>
                    )}
                    {data.updated_at && (
                      <Descriptions.Item label="updated_at">{data.updated_at}</Descriptions.Item>
                    )}
                    {data.hash && (
                      <Descriptions.Item label="hash">
                        <Tag>{data.hash}</Tag>
                      </Descriptions.Item>
                    )}
                  </Descriptions>
                  {data.metadata && (
                    <div style={{ marginTop: 16 }}>
                      <JsonBlock value={data.metadata} label="metadata" defaultOpen />
                    </div>
                  )}
                </>
              ),
            },
            {
              key: "edit",
              label: "编辑",
              children: (
                <Form form={editForm} layout="vertical" onFinish={onEditSubmit}>
                  <Form.Item label="data(记忆内容)" name="data">
                    <TextArea rows={4} />
                  </Form.Item>
                  <Form.Item label="metadata(JSON)" name="metadataText">
                    <TextArea rows={4} />
                  </Form.Item>
                  <Form.Item>
                    <Button type="primary" htmlType="submit" loading={updateMutation.isPending}>
                      保存
                    </Button>
                  </Form.Item>
                </Form>
              ),
            },
            {
              key: "history",
              label: "变更历史",
              children: <HistoryTab memoryId={memoryId!} />,
            },
          ]}
        />
      )}
    </Drawer>
  );
}

function HistoryTab({ memoryId }: { memoryId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "memory-history", memoryId],
    queryFn: () => getMemoryHistory(memoryId),
  });
  if (isFetching) return null;
  if (!data?.results?.length) return <span>无变更历史</span>;
  return <JsonBlock value={data.results} label={`历史记录(${data.results.length})`} defaultOpen />;
}

export type { MemoryItem };
