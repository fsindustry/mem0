import { useState } from "react";
import { Button, Form, Input, Space, App, Alert, Table, Tag, Tooltip, Dropdown, Checkbox, DatePicker, Tabs, Drawer, Modal, Descriptions } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import MemoryFormModal from "./MemoryFormModal";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import { listMemories, deleteMemory, updateMemory, type MemoryItem, type ListMemoriesParams } from "@/api/memories";
import { getProfile, listProfileUsers, type ProfileUserItem } from "@/api/profile";
import { getSummary, listSummarySessions, type SummarySessionItem } from "@/api/summary";
import { useAuthStore } from "@/stores/auth";
import { ReloadOutlined, DownloadOutlined, SettingOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { typeLabel } from "@/utils/memoryLabels";

const { RangePicker } = DatePicker;

type ColKey =
  | "memory" | "user_id" | "agent_id" | "run_id" | "strategy_type"
  | "strategy_name" | "strategy_id" | "created_at" | "id";

interface ColDef {
  key: ColKey;
  label: string;
  defaultVisible: boolean;
}

const ALL_COLUMNS: ColDef[] = [
  { key: "memory", label: "记忆内容", defaultVisible: true },
  { key: "user_id", label: "用户ID", defaultVisible: true },
  { key: "agent_id", label: "Agent ID", defaultVisible: true },
  { key: "run_id", label: "会话ID", defaultVisible: false },
  { key: "strategy_type", label: "策略类型", defaultVisible: true },
  { key: "strategy_name", label: "策略名称", defaultVisible: true },
  { key: "strategy_id", label: "策略ID", defaultVisible: false },
  { key: "created_at", label: "创建时间", defaultVisible: true },
  { key: "id", label: "记忆ID", defaultVisible: false },
];

export default function MemoryListPage() {
  const [activeTab, setActiveTab] = useState("fact");
  return (
    <PageContainer title="记忆列表">
      <Tabs
        activeKey={activeTab}
        onChange={setActiveTab}
        items={[
          { key: "fact", label: "事实记忆", children: <FactListTab /> },
          { key: "profile", label: "用户画像", children: <ProfileListTab /> },
          { key: "summary", label: "会话摘要", children: <SummaryListTab /> },
        ]}
      />
    </PageContainer>
  );
}

// ============ 事实记忆 Tab(服务端分页 + 工具栏 + 列选择 + 时间筛选) ============

function FactListTab() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<ListMemoriesParams>({});
  const [addOpen, setAddOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [visibleCols, setVisibleCols] = useState<ColKey[]>(
    ALL_COLUMNS.filter((c) => c.defaultVisible).map((c) => c.key),
  );
  const [filterForm] = Form.useForm();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);

  const queryKey = [currentProductId, "memories", filters, page, pageSize];
  const { data, isFetching } = useQuery({
    queryKey,
    queryFn: () => listMemories({ ...filters, page, page_size: pageSize }),
    enabled: !!currentProductId,
    placeholderData: (prev) => prev,
  });

  const batchDeleteMutation = useMutation({
    mutationFn: (ids: string[]) => Promise.all(ids.map((id) => deleteMemory(id))),
    onSuccess: () => {
      message.success(`删除 ${selectedIds.length} 条`);
      setSelectedIds([]);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });
    },
    onError: () => message.error("批量删除失败"),
  });

  const renderCell = (key: ColKey) => {
    switch (key) {
      case "memory":
        return {
          title: "记忆内容", dataIndex: "memory", ellipsis: { showTitle: false }, width: 320,
          render: (text: string) => <span title={text} style={{ wordBreak: "break-all" }}>{text}</span>,
        };
      case "user_id": return { title: "用户ID", dataIndex: "user_id", width: 140, ellipsis: true };
      case "agent_id": return { title: "Agent ID", dataIndex: "agent_id", width: 140, ellipsis: true };
      case "run_id": return { title: "会话ID", dataIndex: "run_id", width: 140, ellipsis: true };
      case "strategy_type":
        return {
          title: "策略类型", dataIndex: "strategy_type", width: 100,
          render: (t?: string) => (t ? <Tag color="blue">{typeLabel(t)}</Tag> : "-"),
        };
      case "strategy_name": return { title: "策略名称", dataIndex: "strategy_name", width: 120, ellipsis: true, render: (t?: string) => t || "-" };
      case "strategy_id": return { title: "策略ID", dataIndex: "strategy_id", width: 140, ellipsis: true, render: (t?: string) => t || "-" };
      case "created_at": return { title: "创建时间", dataIndex: "created_at", width: 180, ellipsis: true, render: (t?: string) => t || "-" };
      case "id": return { title: "记忆ID", dataIndex: "id", width: 200, ellipsis: true };
      default: return { title: key, dataIndex: key };
    }
  };

  const columns: ColumnsType<MemoryItem> = [
    ...ALL_COLUMNS.filter((c) => visibleCols.includes(c.key)).map((c) => renderCell(c.key)),
    {
      title: "操作", width: 80, fixed: "right" as const,
      render: (_: unknown, record: MemoryItem) => (
        <Button type="link" size="small" onClick={() => setDetailId(record.id)}>详情</Button>
      ),
    },
  ];

  const applyFilters = () => {
    const v = filterForm.getFieldsValue();
    const next: ListMemoriesParams = {
      user_id: v.user_id || undefined,
      agent_id: v.agent_id || undefined,
      run_id: v.run_id || undefined,
    };
    if (v.timeRange && v.timeRange.length === 2) {
      next.start_time = dayjs(v.timeRange[0]).format("YYYY-MM-DDTHH:mm:ss");
      next.end_time = dayjs(v.timeRange[1]).format("YYYY-MM-DDTHH:mm:ss");
    }
    setPage(1);
    setFilters(next);
  };

  const resetFilters = () => { filterForm.resetFields(); setFilters({}); setPage(1); };
  const refresh = () => queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });

  const exportCsv = () => {
    const rows = data?.results ?? [];
    if (!rows.length) { message.info("无数据可导出"); return; }
    const cols = ALL_COLUMNS.filter((c) => visibleCols.includes(c.key));
    const header = cols.map((c) => c.label).join(",") + ",操作";
    const lines = rows.map((r) =>
      cols.map((c) => {
        const val = c.key === "memory" ? r.memory : (r as unknown as Record<string, unknown>)[c.key];
        return `"${String(val ?? "").replace(/"/g, '""')}"`;
      }).join(",") + ",",
    );
    const csv = "﻿" + [header, ...lines].join("\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `memories_${new Date().toISOString().slice(0, 19)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const colMenuItems = ALL_COLUMNS.map((c) => ({
    key: c.key,
    label: (
      <Checkbox
        checked={visibleCols.includes(c.key)}
        onChange={(e) => {
          setVisibleCols((prev) => e.target.checked ? [...prev, c.key] : prev.filter((k) => k !== c.key));
        }}
      >{c.label}</Checkbox>
    ),
  }));

  return (
    <>
      {!currentProductId && <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />}
      <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 12 }}>
        <Space>
          {selectedIds.length > 0 && (
            <ConfirmButton
              title={`确认删除选中的 ${selectedIds.length} 条记忆?`}
              onConfirm={() => batchDeleteMutation.mutate(selectedIds)}
              danger
              loading={batchDeleteMutation.isPending}
            >批量删除({selectedIds.length})</ConfirmButton>
          )}
          <Button type="primary" onClick={() => setAddOpen(true)}>新增记忆</Button>
          <Tooltip title="刷新"><Button icon={<ReloadOutlined />} onClick={refresh} loading={isFetching} /></Tooltip>
          <Tooltip title="导出当前页为 CSV"><Button icon={<DownloadOutlined />} onClick={exportCsv} /></Tooltip>
          <Dropdown menu={{ items: colMenuItems }} trigger={["click"]}>
            <Tooltip title="选择展示列"><Button icon={<SettingOutlined />}>列</Button></Tooltip>
          </Dropdown>
        </Space>
      </div>

      <Form form={filterForm} layout="inline" style={{ marginBottom: 16 }} onFinish={applyFilters}>
        <Form.Item name="user_id" label="用户ID"><Input allowClear /></Form.Item>
        <Form.Item name="agent_id" label="Agent ID"><Input allowClear /></Form.Item>
        <Form.Item name="run_id" label="会话ID"><Input allowClear /></Form.Item>
        <Form.Item name="timeRange" label="创建时间">
          <RangePicker showTime={{ format: "HH:mm:ss" }} format="YYYY-MM-DD HH:mm:ss" />
        </Form.Item>
        <Form.Item>
          <Space>
            <Button type="primary" htmlType="submit">筛选</Button>
            <Button onClick={resetFilters}>重置</Button>
          </Space>
        </Form.Item>
      </Form>

      <Table<MemoryItem>
        rowKey="id"
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        rowSelection={{
          selectedRowKeys: selectedIds,
          onChange: (keys: React.Key[]) => setSelectedIds(keys as string[]),
        }}
        pagination={{
          current: page, pageSize, total: data?.count ?? 0, showSizeChanger: true,
          showTotal: (t) => `共 ${t} 条`,
          onChange: (p, ps) => { setPage(p); setPageSize(ps); },
        }}
        scroll={{ x: "max-content" }}
        size="middle"
      />

      <MemoryFormModal open={addOpen} onClose={() => setAddOpen(false)} />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </>
  );
}

// ============ 用户画像 Tab(按 userid 粒度) ============

function ProfileListTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const queryClient = useQueryClient();
  const [detailUser, setDetailUser] = useState<string | null>(null);
  const [filterUserId, setFilterUserId] = useState("");

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "profile-users"],
    queryFn: listProfileUsers,
    enabled: !!currentProductId,
  });
  const filtered = (data?.results ?? []).filter((u) =>
    !filterUserId.trim() || u.user_id.toLowerCase().includes(filterUserId.trim().toLowerCase()),
  );

  const columns: ColumnsType<ProfileUserItem> = [
    { title: "用户ID", dataIndex: "user_id", width: 200 },
    { title: "画像条目数", dataIndex: "profile_count", width: 120 },
    { title: "最近更新", dataIndex: "last_updated_at", width: 200, ellipsis: true },
    {
      title: "操作", width: 100,
      render: (_: unknown, r: ProfileUserItem) => (
        <Button type="link" size="small" onClick={() => setDetailUser(r.user_id)}>详情</Button>
      ),
    },
  ];

  return (
    <>
      {!currentProductId && <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />}
      <Input
        placeholder="按用户ID查找"
        value={filterUserId}
        onChange={(e) => setFilterUserId(e.target.value)}
        allowClear
        style={{ width: 260, marginBottom: 16 }}
      />
      <Table<ProfileUserItem>
        rowKey="user_id"
        columns={columns}
        dataSource={filtered}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true, showTotal: (t) => `共 ${t} 个用户` }}
        size="middle"
      />
      <ProfileDetailDrawer
        userId={detailUser}
        onClose={() => setDetailUser(null)}
        onMutated={() => queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-users"] })}
      />
    </>
  );
}

interface ProfileEntry {
  id: string;
  memory: string;
  metadata?: Record<string, unknown>;
}

function ProfileDetailDrawer({
  userId,
  onClose,
  onMutated,
}: {
  userId: string | null;
  onClose: () => void;
  onMutated: () => void;
}) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [editItem, setEditItem] = useState<ProfileEntry | null>(null);
  const [editForm] = Form.useForm();
  const { TextArea } = Input;

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "profile-detail", userId],
    queryFn: () => getProfile({ user_id: userId!, top_k: 200 }),
    enabled: !!userId,
  });
  const list = ((data as { results?: ProfileEntry[] })?.results) ?? [];

  const deleteOne = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-detail", userId] });
      onMutated();
    },
    onError: () => message.error("删除失败"),
  });

  const deleteBatch = useMutation({
    mutationFn: (ids: string[]) => Promise.all(ids.map((id) => deleteMemory(id))),
    onSuccess: () => {
      message.success(`删除 ${selectedIds.length} 条`);
      setSelectedIds([]);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-detail", userId] });
      onMutated();
    },
    onError: () => message.error("批量删除失败"),
  });

  const updateMut = useMutation({
    mutationFn: ({ id, data }: { id: string; data: string }) => updateMemory(id, { data }),
    onSuccess: () => {
      message.success("已更新");
      setEditItem(null);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "profile-detail", userId] });
    },
    onError: () => message.error("更新失败"),
  });

  const entryColumns: ColumnsType<ProfileEntry> = [
    { title: "记忆内容", dataIndex: "memory", ellipsis: true },
    {
      title: "分类", width: 120,
      render: (_: unknown, r: ProfileEntry) => (r.metadata?.category as string) || "-",
    },
    {
      title: "操作", width: 140,
      render: (_: unknown, r: ProfileEntry) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => { setEditItem(r); editForm.setFieldsValue({ data: r.memory }); }}>编辑</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteOne.mutate(r.id)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <Drawer title={`用户画像详情 · ${userId ?? ""}`} open={!!userId} onClose={onClose} width={760} loading={isFetching}>
      {userId && (
        <div>
          <Descriptions column={1} bordered size="small" style={{ marginBottom: 16 }}>
            <Descriptions.Item label="用户ID">{userId}</Descriptions.Item>
            <Descriptions.Item label="画像条目数">{list.length}</Descriptions.Item>
          </Descriptions>

          <div style={{ marginBottom: 8, fontWeight: 600 }}>画像汇总</div>
          <TextArea
            value={list.map((m, i) => `${i + 1}. ${m.memory}`).join("\n")}
            readOnly
            autoSize={{ minRows: 3, maxRows: 10 }}
            style={{ background: "rgba(128,128,128,0.1)", marginBottom: 16 }}
          />

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
            <span style={{ fontWeight: 600 }}>分条目列表({list.length})</span>
            {selectedIds.length > 0 && (
              <ConfirmButton
                title={`确认删除选中的 ${selectedIds.length} 条?`}
                onConfirm={() => deleteBatch.mutate(selectedIds)}
                danger
                loading={deleteBatch.isPending}
              >批量删除({selectedIds.length})</ConfirmButton>
            )}
          </div>
          <Table<ProfileEntry>
            rowKey="id"
            columns={entryColumns}
            dataSource={list}
            size="small"
            rowSelection={{
              selectedRowKeys: selectedIds,
              onChange: (keys: React.Key[]) => setSelectedIds(keys as string[]),
            }}
            pagination={{ pageSize: 10, showSizeChanger: true }}
            scroll={{ x: "max-content" }}
          />
        </div>
      )}

      <Modal
        title="编辑画像条目"
        open={!!editItem}
        onCancel={() => setEditItem(null)}
        onOk={() => editForm.submit()}
        confirmLoading={updateMut.isPending}
      >
        <Form form={editForm} layout="vertical" onFinish={(v) => editItem && updateMut.mutate({ id: editItem.id, data: v.data })}>
          <Form.Item label="记忆内容" name="data" rules={[{ required: true }]}><TextArea rows={4} /></Form.Item>
        </Form>
      </Modal>
    </Drawer>
  );
}

// ============ 会话摘要 Tab(按 session 粒度) ============

function SummaryListTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const queryClient = useQueryClient();
  const [detailSession, setDetailSession] = useState<SummarySessionItem | null>(null);
  const [filterUserId, setFilterUserId] = useState("");
  const [filterRunId, setFilterRunId] = useState("");

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "summary-sessions"],
    queryFn: listSummarySessions,
    enabled: !!currentProductId,
  });
  const filtered = (data?.results ?? []).filter((s) => {
    const uid = filterUserId.trim().toLowerCase();
    const rid = filterRunId.trim().toLowerCase();
    return (!uid || s.user_id.toLowerCase().includes(uid)) && (!rid || s.run_id.toLowerCase().includes(rid));
  });

  const columns: ColumnsType<SummarySessionItem> = [
    { title: "用户ID", dataIndex: "user_id", width: 160 },
    { title: "会话ID", dataIndex: "run_id", width: 180 },
    { title: "摘要条目数", dataIndex: "summary_count", width: 120 },
    { title: "最近更新", dataIndex: "last_updated_at", width: 200, ellipsis: true },
    {
      title: "操作", width: 100,
      render: (_: unknown, r: SummarySessionItem) => (
        <Button type="link" size="small" onClick={() => setDetailSession(r)}>详情</Button>
      ),
    },
  ];

  return (
    <>
      {!currentProductId && <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      }
      <Space style={{ marginBottom: 16 }}>
        <Input
          placeholder="按用户ID查找"
          value={filterUserId}
          onChange={(e) => setFilterUserId(e.target.value)}
          allowClear
          style={{ width: 220 }}
        />
        <Input
          placeholder="按会话ID查找"
          value={filterRunId}
          onChange={(e) => setFilterRunId(e.target.value)}
          allowClear
          style={{ width: 220 }}
        />
      </Space>
      <Table<SummarySessionItem>
        rowKey={(r) => `${r.user_id}|${r.run_id}`}
        columns={columns}
        dataSource={filtered}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true, showTotal: (t) => `共 ${t} 个会话` }}
        size="middle"
      />
      <SummaryDetailDrawer
        session={detailSession}
        onClose={() => setDetailSession(null)}
        onMutated={() => queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-sessions"] })}
      />
    </>
  );
}

interface SummaryEntry {
  id: string;
  memory: string;
  section?: string;
  metadata?: Record<string, unknown>;
}

function SummaryDetailDrawer({
  session,
  onClose,
  onMutated,
}: {
  session: SummarySessionItem | null;
  onClose: () => void;
  onMutated: () => void;
}) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [editItem, setEditItem] = useState<SummaryEntry | null>(null);
  const [editForm] = Form.useForm();
  const { TextArea } = Input;

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "summary-detail", session?.user_id, session?.run_id],
    queryFn: () => getSummary({ user_id: session!.user_id, run_id: session!.run_id, top_k: 200 }),
    enabled: !!session,
  });
  const list = ((data as { results?: SummaryEntry[] })?.results) ?? [];

  const deleteOne = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-detail", session?.user_id, session?.run_id] });
      onMutated();
    },
    onError: () => message.error("删除失败"),
  });

  const deleteBatch = useMutation({
    mutationFn: (ids: string[]) => Promise.all(ids.map((id) => deleteMemory(id))),
    onSuccess: () => {
      message.success(`删除 ${selectedIds.length} 条`);
      setSelectedIds([]);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-detail", session?.user_id, session?.run_id] });
      onMutated();
    },
    onError: () => message.error("批量删除失败"),
  });

  const updateMut = useMutation({
    mutationFn: ({ id, data }: { id: string; data: string }) => updateMemory(id, { data }),
    onSuccess: () => {
      message.success("已更新");
      setEditItem(null);
      queryClient.invalidateQueries({ queryKey: [currentProductId, "summary-detail", session?.user_id, session?.run_id] });
    },
    onError: () => message.error("更新失败"),
  });

  const entryColumns: ColumnsType<SummaryEntry> = [
    { title: "章节", dataIndex: "section", width: 120, render: (s?: string) => (s ? <Tag>{s}</Tag> : "-") },
    { title: "记忆内容", dataIndex: "memory", ellipsis: true },
    {
      title: "操作", width: 140,
      render: (_: unknown, r: SummaryEntry) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => { setEditItem(r); editForm.setFieldsValue({ data: r.memory }); }}>编辑</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteOne.mutate(r.id)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <Drawer
      title={`会话摘要详情 · ${session ? `${session.user_id} / ${session.run_id}` : ""}`}
      open={!!session}
      onClose={onClose}
      width={760}
      loading={isFetching}
    >
      {session && (
        <div>
          <Descriptions column={1} bordered size="small" style={{ marginBottom: 16 }}>
            <Descriptions.Item label="用户ID">{session.user_id}</Descriptions.Item>
            <Descriptions.Item label="会话ID">{session.run_id}</Descriptions.Item>
            <Descriptions.Item label="摘要条目数">{list.length}</Descriptions.Item>
          </Descriptions>

          <div style={{ marginBottom: 8, fontWeight: 600 }}>会话摘要汇总</div>
          <TextArea
            value={list.map((m, i) => `${i + 1}. [${m.section ?? ""}] ${m.memory}`).join("\n")}
            readOnly
            autoSize={{ minRows: 3, maxRows: 10 }}
            style={{ background: "rgba(128,128,128,0.1)", marginBottom: 16 }}
          />

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
            <span style={{ fontWeight: 600 }}>分条目列表({list.length})</span>
            {selectedIds.length > 0 && (
              <ConfirmButton
                title={`确认删除选中的 ${selectedIds.length} 条?`}
                onConfirm={() => deleteBatch.mutate(selectedIds)}
                danger
                loading={deleteBatch.isPending}
              >批量删除({selectedIds.length})</ConfirmButton>
            )}
          </div>
          <Table<SummaryEntry>
            rowKey="id"
            columns={entryColumns}
            dataSource={list}
            size="small"
            rowSelection={{
              selectedRowKeys: selectedIds,
              onChange: (keys: React.Key[]) => setSelectedIds(keys as string[]),
            }}
            pagination={{ pageSize: 10, showSizeChanger: true }}
            scroll={{ x: "max-content" }}
          />
        </div>
      )}

      <Modal
        title="编辑摘要条目"
        open={!!editItem}
        onCancel={() => setEditItem(null)}
        onOk={() => editForm.submit()}
        confirmLoading={updateMut.isPending}
      >
        <Form form={editForm} layout="vertical" onFinish={(v) => editItem && updateMut.mutate({ id: editItem.id, data: v.data })}>
          <Form.Item label="记忆内容" name="data" rules={[{ required: true }]}><TextArea rows={4} /></Form.Item>
        </Form>
      </Modal>
    </Drawer>
  );
}
