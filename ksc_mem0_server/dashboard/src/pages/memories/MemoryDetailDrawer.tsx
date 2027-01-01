import { Drawer, Descriptions, Tabs, Form, Input, Button, Tag, App, Alert, Spin } from "antd";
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
import { typeLabel } from "@/utils/memoryLabels";
import { getProfile } from "@/api/profile";
import { getSummary } from "@/api/summary";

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

  const mtype = data?.memory_type;
  const titleType = mtype ? `【${typeLabel(mtype)}】` : "";

  return (
    <Drawer
      title={`记忆详情 ${titleType} ${memoryId ?? ""}`}
      open={!!memoryId}
      onClose={onClose}
      width={720}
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
                    {mtype && (
                      <Descriptions.Item label="记忆类型">
                        <Tag color="blue">{typeLabel(mtype)}</Tag>
                      </Descriptions.Item>
                    )}
                    <Descriptions.Item label="memory">{data.memory}</Descriptions.Item>
                    {data.user_id && (
                      <Descriptions.Item label="用户ID">{data.user_id}</Descriptions.Item>
                    )}
                    {data.agent_id && (
                      <Descriptions.Item label="Agent ID">{data.agent_id}</Descriptions.Item>
                    )}
                    {data.run_id && (
                      <Descriptions.Item label="会话ID">{data.run_id}</Descriptions.Item>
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
                  {/* 用户画像:汇总展示该用户所有画像记忆 */}
                  {mtype === "profile" && data.user_id && (
                    <div style={{ marginTop: 16 }}>
                      <ProfileSummary userId={data.user_id} />
                    </div>
                  )}
                  {/* 会话摘要:汇总展示该用户所有会话摘要记忆 */}
                  {mtype === "summary" && data.user_id && (
                    <div style={{ marginTop: 16 }}>
                      <SummarySummary userId={data.user_id} runId={data.run_id} />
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

/** 画像汇总:只读展示该用户所有画像记忆。 */
function ProfileSummary({ userId }: { userId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching, isError } = useQuery({
    queryKey: [currentProductId, "memory-detail-profile-summary", userId],
    queryFn: () => getProfile({ user_id: userId, top_k: 100 }),
    enabled: !!userId,
  });
  const list = ((data as { results?: Array<{ id?: string; memory?: string }> })?.results) ?? [];
  return (
    <div>
      <div style={{ marginBottom: 8, fontWeight: 600 }}>该用户全部画像记忆汇总({list.length})</div>
      {isFetching && <Spin size="small" />}
      {isError && <Alert type="error" message="加载画像汇总失败" showIcon />}
      {!isFetching && !isError && (
        <TextArea
          value={list.map((m, i) => `${i + 1}. ${m.memory ?? ""}`).join("\n")}
          readOnly
          autoSize={{ minRows: 3, maxRows: 12 }}
          style={{ background: "rgba(128,128,128,0.1)" }}
        />
      )}
    </div>
  );
}

/** 会话摘要汇总:只读展示该用户所有会话摘要记忆。 */
function SummarySummary({ userId, runId }: { userId: string; runId?: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching, isError } = useQuery({
    queryKey: [currentProductId, "memory-detail-summary-summary", userId, runId],
    queryFn: () => getSummary({ user_id: userId, run_id: runId || undefined, top_k: 100 }),
    enabled: !!userId,
  });
  const list = ((data as { results?: Array<{ id?: string; memory?: string; section?: string }> })?.results) ?? [];
  return (
    <div>
      <div style={{ marginBottom: 8, fontWeight: 600 }}>该用户全部会话摘要汇总({list.length})</div>
      {isFetching && <Spin size="small" />}
      {isError && <Alert type="error" message="加载会话摘要汇总失败" showIcon />}
      {!isFetching && !isError && (
        <TextArea
          value={list.map((m, i) => `${i + 1}. [${m.section ?? ""}] ${m.memory ?? ""}`).join("\n")}
          readOnly
          autoSize={{ minRows: 3, maxRows: 12 }}
          style={{ background: "rgba(128,128,128,0.1)" }}
        />
      )}
    </div>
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
