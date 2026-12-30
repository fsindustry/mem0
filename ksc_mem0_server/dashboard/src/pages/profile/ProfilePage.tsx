import { useState } from "react";
import {
  Tabs,
  Form,
  Input,
  Button,
  Table,
  Tag,
  Space,
  Card,
  Modal,
  Select,
  Collapse,
  List,
  App,
  Alert,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import {
  searchProfile,
  getProfile,
  triggerProfile,
  type ProfileSearchResult,
} from "@/api/profile";
import {
  searchSummary,
  getSummary,
  triggerSummary,
  type SummaryItem,
  type SummarySearchResult,
} from "@/api/summary";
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
} from "@/api/digests";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

export default function ProfilePage() {
  const [userId, setUserId] = useState("");
  return (
    <PageContainer title="画像与摘要">
      <Alert
        type="info"
        showIcon
        message="所有操作需指定 user_id"
        style={{ marginBottom: 16 }}
      />
      <Input
        placeholder="输入 user_id"
        value={userId}
        onChange={(e) => setUserId(e.target.value)}
        style={{ width: 320, marginBottom: 16 }}
      />
      <Tabs
        items={[
          { key: "profile", label: "用户画像", children: <ProfileTab userId={userId} /> },
          { key: "summary", label: "会话摘要", children: <SummaryTab userId={userId} /> },
          { key: "digests", label: "摘要盒 Digests", children: <DigestsTab userId={userId} /> },
        ]}
      />
    </PageContainer>
  );
}

function ProfileTab({ userId }: { userId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const [query, setQuery] = useState("");
  const [searchResult, setSearchResult] = useState<ProfileSearchResult[]>([]);

  const { data: listData, isFetching } = useQuery({
    queryKey: [currentProductId, "profile-list", userId],
    queryFn: () => getProfile({ user_id: userId, top_k: 100 }),
    enabled: !!userId,
  });
  const list = (listData as { results?: Array<{ id: string; memory: string; metadata?: Record<string, unknown> }> })?.results ?? [];

  const searchMutation = useMutation({
    mutationFn: () => searchProfile({ query, user_id: userId, top_k: 20 }),
    onSuccess: (d) => setSearchResult(d.results ?? []),
    onError: () => message.error("检索失败"),
  });

  const triggerMutation = useMutation({
    mutationFn: () => triggerProfile({ user_id: userId, inputs: [] }),
    onSuccess: (d) => message.success(`已触发,event_id=${d.event_id}`),
    onError: () => message.error("触发失败"),
  });

  const columns: ColumnsType<ProfileSearchResult> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    { title: "score", dataIndex: "score", width: 100, render: (s) => <Tag color="blue">{s?.toFixed(4)}</Tag> },
  ];

  const listColumns: ColumnsType<{ id: string; memory: string }> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Input.TextArea
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="检索 query"
          style={{ width: 400 }}
          rows={1}
        />
        <Button disabled={!userId || !query} loading={searchMutation.isPending} onClick={() => searchMutation.mutate()}>
          检索
        </Button>
        <Button disabled={!userId} loading={triggerMutation.isPending} onClick={() => triggerMutation.mutate()}>
          手动触发画像
        </Button>
      </Space>
      {searchResult.length > 0 && (
        <Card title="检索结果" style={{ marginBottom: 16 }}>
          <Table rowKey="id" columns={columns} dataSource={searchResult} pagination={{ pageSize: 10 }} size="small" />
        </Card>
      )}
      <Card title="画像列表">
        <Table rowKey="id" columns={listColumns} dataSource={list} loading={isFetching} pagination={{ pageSize: 20 }} size="small" />
      </Card>
    </div>
  );
}

function SummaryTab({ userId }: { userId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const [query, setQuery] = useState("");
  const [runId, setRunId] = useState("");
  const [searchResult, setSearchResult] = useState<SummarySearchResult[]>([]);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "summary-list", userId],
    queryFn: () => getSummary({ user_id: userId, top_k: 100 }),
    enabled: !!userId,
  });

  const searchMutation = useMutation({
    mutationFn: () => searchSummary({ query, user_id: userId, run_id: runId || undefined, top_k: 20 }),
    onSuccess: (d) => setSearchResult(d.results ?? []),
    onError: () => message.error("检索失败"),
  });

  const triggerMutation = useMutation({
    mutationFn: () => triggerSummary({ user_id: userId, run_id: runId, inputs: [] }),
    onSuccess: (d) => message.success(`已触发,event_id=${d.event_id}`),
    onError: () => message.error("触发失败"),
  });

  const columns: ColumnsType<SummaryItem> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "section", dataIndex: "section", width: 120, render: (s) => <Tag>{s}</Tag> },
    { title: "memory", dataIndex: "memory", ellipsis: true },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }} wrap>
        <Input placeholder="run_id" value={runId} onChange={(e) => setRunId(e.target.value)} style={{ width: 200 }} />
        <Input.TextArea value={query} onChange={(e) => setQuery(e.target.value)} placeholder="检索 query" style={{ width: 400 }} rows={1} />
        <Button disabled={!userId || !query} loading={searchMutation.isPending} onClick={() => searchMutation.mutate()}>检索</Button>
        <Button disabled={!userId || !runId} loading={triggerMutation.isPending} onClick={() => triggerMutation.mutate()}>触发摘要</Button>
      </Space>
      {searchResult.length > 0 && (
        <Card title="检索结果" style={{ marginBottom: 16 }}>
          <Table rowKey="id" columns={columns} dataSource={searchResult} pagination={{ pageSize: 10 }} size="small" />
        </Card>
      )}
      <Card title="摘要列表">
        <Table rowKey="id" columns={columns} dataSource={data?.results ?? []} loading={isFetching} pagination={{ pageSize: 20 }} size="small" />
      </Card>
    </div>
  );
}

function DigestsTab({ userId }: { userId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [sealOpen, setSealOpen] = useState(false);
  const [sealForm] = Form.useForm();

  const { data: settings } = useQuery({
    queryKey: [currentProductId, "digest-settings", userId],
    queryFn: () => getDigestSettings({ owner_id: userId }),
    enabled: !!userId,
  });
  const { data: scenes } = useQuery({
    queryKey: [currentProductId, "digest-scenes", userId],
    queryFn: () => listScenes({ owner_id: userId }),
    enabled: !!userId,
  });
  const { data: memboxes } = useQuery({
    queryKey: [currentProductId, "digest-memboxes", userId],
    queryFn: () => listMemboxes({ user_id: userId }),
    enabled: !!userId,
  });
  const { data: feedback } = useQuery({
    queryKey: [currentProductId, "digest-feedback", userId],
    queryFn: () => listFeedback({ owner_id: userId }),
    enabled: !!userId,
  });
  const { data: versions } = useQuery({
    queryKey: [currentProductId, "digest-versions", userId],
    queryFn: () => listVersions({ owner_id: userId }),
    enabled: !!userId,
  });

  const settingsMutation = useMutation({
    mutationFn: (body: { owner_type?: string; owner_id: string; memory_range?: string }) =>
      updateDigestSettings(body),
    onSuccess: () => {
      message.success("设置已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-settings", userId] });
    },
    onError: () => message.error("更新失败"),
  });

  const sealMutation = useMutation({
    mutationFn: (body: { owner_id: string; messages: string[] }) => sealDigest(body),
    onSuccess: (d) => {
      message.success(`已封装,box_id=${d.box_id}`);
      setSealOpen(false);
      sealForm.resetFields();
    },
    onError: () => message.error("封装失败"),
  });

  const aggregateMutation = useMutation({
    mutationFn: () => aggregateDigest({ owner_id: userId }),
    onSuccess: () => message.success("已触发聚合"),
    onError: () => message.error("聚合失败"),
  });

  const fbAddMutation = useMutation({
    mutationFn: (content: string) => addFeedback({ content }, { owner_id: userId }),
    onSuccess: () => {
      message.success("已添加反馈");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-feedback", userId] });
    },
    onError: () => message.error("添加失败"),
  });

  const fbDeleteMutation = useMutation({
    mutationFn: (id: string) => deleteFeedback(id, { owner_id: userId }),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "digest-feedback", userId] });
    },
    onError: () => message.error("删除失败"),
  });

  const sceneColumns: ColumnsType<{ id: string; scene_name: string; content: string; version_id: string }> = [
    { title: "scene_id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "名称", dataIndex: "scene_name", width: 140 },
    { title: "content", dataIndex: "content", ellipsis: true },
    { title: "version", dataIndex: "version_id", width: 160, ellipsis: true },
  ];

  const memboxColumns: ColumnsType<{ id: string; topic: string; content: string }> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "topic", dataIndex: "topic", width: 160 },
    { title: "content", dataIndex: "content", ellipsis: true },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Button disabled={!userId} onClick={() => setSealOpen(true)}>封装 MemBox</Button>
        <Button disabled={!userId} loading={aggregateMutation.isPending} onClick={() => aggregateMutation.mutate()}>触发聚合</Button>
      </Space>

      <Card title="Digests 设置" style={{ marginBottom: 16 }}>
        <Form
          layout="inline"
          onFinish={(v) => settingsMutation.mutate({ owner_id: userId, memory_range: v.memory_range })}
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
        <Table rowKey="id" columns={sceneColumns} dataSource={scenes?.results ?? []} pagination={{ pageSize: 10 }} size="small" scroll={{ x: "max-content" }} />
      </Card>

      <Card title="MemBox 列表" style={{ marginBottom: 16 }}>
        <Table rowKey="id" columns={memboxColumns} dataSource={memboxes?.results ?? []} pagination={{ pageSize: 10 }} size="small" scroll={{ x: "max-content" }} />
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
                <ConfirmButton key="del" title="确认删除?" onConfirm={() => fbDeleteMutation.mutate(item.id ?? item.feedback_id ?? "")} danger>
                  删除
                </ConfirmButton>,
              ]}
            >
              <List.Item.Meta description={item.content} />
            </List.Item>
          )}
        />
      </Card>

      <Card title="版本链">
        <Collapse
          items={(versions?.results ?? []).map((v, i) => ({
            key: v.id ?? i,
            label: v.id,
            children: <pre style={{ whiteSpace: "pre-wrap" }}>{v.content}</pre>,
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
            const messages = (v.messagesText as string).split("\n").map((s) => s.trim()).filter(Boolean);
            sealMutation.mutate({ owner_id: userId, messages });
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
