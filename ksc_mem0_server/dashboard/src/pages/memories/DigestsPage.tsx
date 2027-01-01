import { useState } from "react";
import {
  Card,
  Form,
  Input,
  Button,
  Table,
  Collapse,
  List,
  Modal,
  Select,
  App,
  Alert,
  Space,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import JsonBlock from "@/components/JsonBlock";
import {
  getDigestSettings,
  updateDigestSettings,
  sealDigest,
  aggregateDigest,
  listScenes,
  listMemboxes,
  listFeedback,
  addFeedback,
  deleteFeedback,
  listVersions,
  type SceneItem,
  type MemboxItem,
} from "@/api/digests";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

export default function DigestsPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [ownerId, setOwnerId] = useState("");

  return (
    <PageContainer title="摘要盒 Digests">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Alert type="info" showIcon message="所有操作需指定 owner_id(通常为 user_id)" style={{ marginBottom: 16 }} />
      <Input
        placeholder="输入 owner_id"
        value={ownerId}
        onChange={(e) => setOwnerId(e.target.value)}
        style={{ width: 320, marginBottom: 16 }}
      />
      {ownerId && <DigestsBody ownerId={ownerId} />}
    </PageContainer>
  );
}

function DigestsBody({ ownerId }: { ownerId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [sealOpen, setSealOpen] = useState(false);
  const [sealForm] = Form.useForm();

  const { data: settings } = useQuery({
    queryKey: [currentProductId, "digest-settings", ownerId],
    queryFn: () => getDigestSettings({ owner_id: ownerId }),
  });
  const { data: scenes } = useQuery({
    queryKey: [currentProductId, "digest-scenes", ownerId],
    queryFn: () => listScenes({ owner_id: ownerId }),
  });
  const { data: memboxes } = useQuery({
    queryKey: [currentProductId, "digest-memboxes", ownerId],
    queryFn: () => listMemboxes({ user_id: ownerId }),
  });
  const { data: feedback } = useQuery({
    queryKey: [currentProductId, "digest-feedback", ownerId],
    queryFn: () => listFeedback({ owner_id: ownerId }),
  });
  const { data: versions } = useQuery({
    queryKey: [currentProductId, "digest-versions", ownerId],
    queryFn: () => listVersions({ owner_id: ownerId }),
  });

  const settingsMutation = useMutation({
    mutationFn: (body: { owner_type?: string; owner_id: string; memory_range?: string }) =>
      updateDigestSettings(body),
    onSuccess: () => {
      message.success("设置已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-settings", ownerId] });
    },
    onError: () => message.error("更新失败"),
  });

  const sealMutation = useMutation({
    mutationFn: (body: { owner_id: string; messages: string[] }) => sealDigest(body),
    onSuccess: (d) => {
      message.success(`已封装,box_id=${d.box_id}`);
      setSealOpen(false);
      sealForm.resetFields();
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-memboxes", ownerId] });
    },
    onError: () => message.error("封装失败"),
  });

  const aggregateMutation = useMutation({
    mutationFn: () => aggregateDigest({ owner_id: ownerId }),
    onSuccess: () => {
      message.success("已触发聚合");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-scenes", ownerId] });
    },
    onError: () => message.error("聚合失败"),
  });

  const fbAddMutation = useMutation({
    mutationFn: (content: string) => addFeedback({ content }, { owner_id: ownerId }),
    onSuccess: () => {
      message.success("已添加反馈");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-feedback", ownerId] });
    },
    onError: () => message.error("添加失败"),
  });

  const fbDeleteMutation = useMutation({
    mutationFn: (id: string) => deleteFeedback(id, { owner_id: ownerId }),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-feedback", ownerId] });
    },
    onError: () => message.error("删除失败"),
  });

  const sceneColumns: ColumnsType<SceneItem> = [
    { title: "scene_id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "名称", dataIndex: "scene_name", width: 140 },
    { title: "content", dataIndex: "content", ellipsis: true },
    { title: "version", dataIndex: "version_id", width: 160, ellipsis: true },
  ];

  const memboxColumns: ColumnsType<MemboxItem> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "topic", dataIndex: "topic", width: 160 },
    { title: "content", dataIndex: "content", ellipsis: true },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Button onClick={() => setSealOpen(true)}>封装 MemBox</Button>
        <Button loading={aggregateMutation.isPending} onClick={() => aggregateMutation.mutate()}>
          触发聚合
        </Button>
      </Space>

      <Card title="Digests 设置" style={{ marginBottom: 16 }}>
        <Form
          layout="inline"
          onFinish={(v) => settingsMutation.mutate({ owner_id: ownerId, memory_range: v.memory_range })}
        >
          <Form.Item label="memory_range" name="memory_range" initialValue={settings?.memory_range}>
            <Select
              style={{ width: 200 }}
              options={[
                { label: "LAST_3_MONTHS", value: "LAST_3_MONTHS" },
                { label: "LAST_6_MONTHS", value: "LAST_6_MONTHS" },
                { label: "LAST_1_YEAR", value: "LAST_1_YEAR" },
              ]}
            />
          </Form.Item>
          <Form.Item>
            <Button htmlType="submit" loading={settingsMutation.isPending}>保存</Button>
          </Form.Item>
        </Form>
      </Card>

      <Card title="场景列表" style={{ marginBottom: 16 }}>
        <Table<SceneItem>
          rowKey="id"
          columns={sceneColumns}
          dataSource={scenes?.results ?? []}
          pagination={{ pageSize: 10 }}
          size="small"
          scroll={{ x: "max-content" }}
        />
      </Card>

      <Card title="MemBox 列表" style={{ marginBottom: 16 }}>
        <Table<MemboxItem>
          rowKey="id"
          columns={memboxColumns}
          dataSource={memboxes?.results ?? []}
          pagination={{ pageSize: 10 }}
          size="small"
          scroll={{ x: "max-content" }}
        />
      </Card>

      <Card title="反馈" style={{ marginBottom: 16 }}>
        <Input.Search
          placeholder="输入反馈内容后回车添加"
          enterButton="添加"
          onSearch={(v) => v && fbAddMutation.mutate(v)}
          style={{ width: 400, marginBottom: 16 }}
        />
        <List
          dataSource={(feedback?.results ?? []) as Array<{ id?: string; content?: string; feedback_id?: string }>}
          renderItem={(item) => (
            <List.Item
              actions={[
                <ConfirmButton
                  key="del"
                  title="确认删除?"
                  onConfirm={() => fbDeleteMutation.mutate(item.id ?? item.feedback_id ?? "")}
                  danger
                >
                  删除
                </ConfirmButton>,
              ]}
            >
              <List.Item.Meta description={item.content} />
            </List.Item>
          )}
        />
      </Card>

      <Card title="版本链" style={{ marginBottom: 16 }}>
        <Collapse
          items={(versions?.results ?? []).map((v, i) => ({
            key: v.id ?? i,
            label: v.id,
            children: <JsonBlock value={v.content} label="content" defaultOpen />,
          }))}
        />
      </Card>

      <Modal
        title="封装 MemBox"
        open={sealOpen}
        onCancel={() => setSealOpen(false)}
        onOk={() => sealForm.submit()}
        confirmLoading={sealMutation.isPending}
      >
        <Form
          form={sealForm}
          layout="vertical"
          onFinish={(v) => {
            const messages = (v.messagesText as string)
              .split("\n")
              .map((s) => s.trim())
              .filter(Boolean);
            sealMutation.mutate({ owner_id: ownerId, messages });
          }}
        >
          <Form.Item label="messages(每行一条)" name="messagesText" rules={[{ required: true }]}>
            <TextArea rows={4} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
