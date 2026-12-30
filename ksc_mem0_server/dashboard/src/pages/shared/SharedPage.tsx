import { useState } from "react";
import {
  Button,
  Table,
  Tag,
  Modal,
  Form,
  Input,
  Switch,
  Drawer,
  Tabs,
  Space,
  App,
  Alert,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import {
  listSpaces,
  createSpace,
  deleteSpace,
  triggerSpace,
  updateSpaceEnabled,
  listMembers,
  addMembers,
  removeMembers,
  listRules,
  createRule,
  deleteRule,
  listSpaceMemories,
  searchSpaceMemories,
  sid,
  type SharedSpace,
} from "@/api/sharedSpaces";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

export default function SharedPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "spaces"],
    queryFn: () => listSpaces({ limit: 100 }),
    enabled: !!currentProductId,
  });

  const createMutation = useMutation({
    mutationFn: (body: { name: string; extract_enabled?: boolean; extract_prompt?: string }) =>
      createSpace(body),
    onSuccess: () => {
      message.success("创建成功");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "spaces"] });
      setAddOpen(false);
      form.resetFields();
    },
    onError: () => message.error("创建失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteSpace(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "spaces"] });
    },
    onError: () => message.error("删除失败"),
  });

  const triggerMutation = useMutation({
    mutationFn: (id: string) => triggerSpace(id),
    onSuccess: (d) => message.success(`触发:${d.triggered}`),
    onError: () => message.error("触发失败"),
  });

  const enableMutation = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      updateSpaceEnabled(id, enabled),
    onSuccess: () => {
      message.success("已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "spaces"] });
    },
    onError: () => message.error("更新失败"),
  });

  const columns: ColumnsType<SharedSpace> = [
    { title: "name", dataIndex: "name", width: 160 },
    { title: "instance", dataIndex: "instance_name", width: 140, ellipsis: true },
    {
      title: "抽取",
      dataIndex: "extract_enabled",
      width: 80,
      render: (e: boolean, r: SharedSpace) => (
        <Switch
          checked={e}
          onChange={(checked) => enableMutation.mutate({ id: sid(r), enabled: checked })}
        />
      ),
    },
    { title: "pending_tokens", dataIndex: "pending_tokens", width: 120 },
    { title: "create_time", dataIndex: "create_time", width: 180 },
    {
      title: "操作",
      width: 180,
      render: (_: unknown, r: SharedSpace) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => setDetailId(sid(r))}>
            详情
          </Button>
          <Button type="link" size="small" onClick={() => triggerMutation.mutate(sid(r))}>
            抽取
          </Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(sid(r))} danger>
            删除
          </ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <PageContainer
      title="共享空间"
      extra={
        <Button type="primary" onClick={() => setAddOpen(true)}>
          新建空间
        </Button>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <Table<SharedSpace>
        rowKey={(r) => sid(r)}
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        pagination={{ pageSize: 20 }}
        scroll={{ x: "max-content" }}
      />

      <Modal
        title="新建空间"
        open={addOpen}
        onCancel={() => setAddOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={createMutation.isPending}
      >
        <Form form={form} layout="vertical" onFinish={(v) => createMutation.mutate(v)}>
          <Form.Item label="name" name="name" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item label="instance_id" name="instance_id">
            <Input />
          </Form.Item>
          <Form.Item label="instance_name" name="instance_name">
            <Input />
          </Form.Item>
          <Form.Item label="抽取开关" name="extract_enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item label="extract_prompt" name="extract_prompt">
            <TextArea rows={3} />
          </Form.Item>
        </Form>
      </Modal>

      <SpaceDetailDrawer spaceId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}

function SpaceDetailDrawer({
  spaceId,
  onClose,
}: {
  spaceId: string | null;
  onClose: () => void;
}) {
  return (
    <Drawer title="空间详情" open={!!spaceId} onClose={onClose} width={760}>
      {spaceId && (
        <Tabs
          items={[
            { key: "members", label: "成员", children: <MembersTab spaceId={spaceId} /> },
            { key: "rules", label: "规则", children: <RulesTab spaceId={spaceId} /> },
            { key: "memories", label: "共享记忆", children: <MemoriesTab spaceId={spaceId} /> },
          ]}
        />
      )}
    </Drawer>
  );
}

function MembersTab({ spaceId }: { spaceId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [form] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "space-members", spaceId],
    queryFn: () => listMembers(spaceId, { limit: 200 }),
  });

  const addMutation = useMutation({
    mutationFn: (members: Array<{ member_id: string; member_type: string }>) =>
      addMembers(spaceId, members),
    onSuccess: (d) => {
      message.success(`添加 ${d.added?.length ?? 0}`);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "space-members", spaceId] });
      form.resetFields();
    },
    onError: () => message.error("添加失败"),
  });

  const removeMutation = useMutation({
    mutationFn: (members: Array<{ member_id: string; member_type: string }>) =>
      removeMembers(spaceId, members),
    onSuccess: (d) => {
      message.success(`移除 ${d.removed}`);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "space-members", spaceId] });
    },
    onError: () => message.error("移除失败"),
  });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const columns: ColumnsType<any> = [
    { title: "member_id", dataIndex: "member_id", width: 200 },
    { title: "member_type", dataIndex: "member_type", width: 140, render: (t) => <Tag>{t}</Tag> },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: { member_id: string; member_type: string }) => (
        <ConfirmButton title="确认移除?" onConfirm={() => removeMutation.mutate([r])} danger>
          移除
        </ConfirmButton>
      ),
    },
  ];

  return (
    <div>
      <Form
        form={form}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={(v) => addMutation.mutate([{ member_id: v.member_id, member_type: v.member_type }])}
      >
        <Form.Item name="member_id" rules={[{ required: true }]}>
          <Input placeholder="member_id" />
        </Form.Item>
        <Form.Item name="member_type" rules={[{ required: true }]}>
          <Input placeholder="member_type" />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit" loading={addMutation.isPending}>
            添加
          </Button>
        </Form.Item>
      </Form>
      <Table
        rowKey={(r: { member_id: string }) => r.member_id}
        columns={columns}
        dataSource={(data?.results ?? []) as Array<{ member_id: string; member_type: string }>}
        loading={isFetching}
        pagination={false}
        size="small"
      />
    </div>
  );
}

function RulesTab({ spaceId }: { spaceId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [content, setContent] = useState("");

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "space-rules", spaceId],
    queryFn: () => listRules(spaceId),
  });

  const createMutation = useMutation({
    mutationFn: (c: string) => createRule(spaceId, c),
    onSuccess: () => {
      message.success("已添加");
      setContent("");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "space-rules", spaceId] });
    },
    onError: () => message.error("添加失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (ruleId: string) => deleteRule(spaceId, ruleId),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "space-rules", spaceId] });
    },
    onError: () => message.error("删除失败"),
  });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const columns: ColumnsType<any> = [
    { title: "id", dataIndex: "rule_id", width: 200, ellipsis: true },
    { title: "content", dataIndex: "content", ellipsis: true },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: { rule_id?: string; id?: string }) => (
        <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.rule_id ?? r.id ?? "")} danger>
          删除
        </ConfirmButton>
      ),
    },
  ];

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Input.TextArea
          value={content}
          onChange={(e) => setContent(e.target.value)}
          placeholder="规则内容"
          style={{ width: 500 }}
          rows={2}
        />
        <Button type="primary" disabled={!content} loading={createMutation.isPending} onClick={() => createMutation.mutate(content)}>
          添加
        </Button>
      </Space>
      <Table
        rowKey={(r: { rule_id?: string; id?: string }) => r.rule_id ?? r.id ?? ""}
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        pagination={false}
        size="small"
      />
    </div>
  );
}

function MemoriesTab({ spaceId }: { spaceId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [query, setQuery] = useState("");
  const [searchResult, setSearchResult] = useState<unknown[]>([]);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "space-memories", spaceId],
    queryFn: () => listSpaceMemories(spaceId, 100),
  });

  const searchMutation = useMutation({
    mutationFn: () => searchSpaceMemories(spaceId, { query, top_k: 20 }),
    onSuccess: (d) => setSearchResult(d.results ?? []),
  });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const columns: ColumnsType<any> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    { title: "score", dataIndex: "score", width: 100, render: (s: number) => (s != null ? <Tag color="blue">{s.toFixed(4)}</Tag> : "-") },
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
        <Button disabled={!query} loading={searchMutation.isPending} onClick={() => searchMutation.mutate()}>
          检索
        </Button>
      </Space>
      {searchResult.length > 0 ? (
        <Table rowKey="id" columns={columns} dataSource={searchResult} pagination={{ pageSize: 10 }} size="small" />
      ) : (
        <Table rowKey="id" columns={columns} dataSource={data?.results ?? []} loading={isFetching} pagination={{ pageSize: 10 }} size="small" />
      )}
    </div>
  );
}
