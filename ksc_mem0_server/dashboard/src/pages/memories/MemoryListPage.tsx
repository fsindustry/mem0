import { useState } from "react";
import { Button, Form, Input, Space, App, Alert, Table, Tag, Tooltip, Dropdown, Checkbox, DatePicker, Tabs } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import MemoryFormModal from "./MemoryFormModal";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import { listMemories, deleteMemory, type MemoryItem, type ListMemoriesParams } from "@/api/memories";
import { getProfile } from "@/api/profile";
import { getSummary } from "@/api/summary";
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

// ============ 用户画像 Tab(客户端分页,需指定 user_id) ============

interface ProfileItem {
  id: string;
  memory: string;
  metadata?: Record<string, unknown>;
}

function ProfileListTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const queryClient = useQueryClient();
  const { message } = App.useApp();
  const [userId, setUserId] = useState("");
  const [detailId, setDetailId] = useState<string | null>(null);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "memories-profile-tab", userId],
    queryFn: () => getProfile({ user_id: userId, top_k: 200 }),
    enabled: !!currentProductId && !!userId,
  });
  const list = ((data as { results?: ProfileItem[] })?.results) ?? [];

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories-profile-tab", userId] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<ProfileItem> = [
    { title: "记忆ID", dataIndex: "id", width: 200, ellipsis: true },
    { title: "记忆内容", dataIndex: "memory", ellipsis: true },
    {
      title: "用户ID", width: 120, ellipsis: true,
      render: (_: unknown, r: ProfileItem) => (r.metadata?.user_id as string) || "-",
    },
    {
      title: "分类", width: 120,
      render: (_: unknown, r: ProfileItem) => {
        const c = r.metadata?.category as string;
        return c ? <Tag color="blue">{typeLabel(c) !== c ? typeLabel(c) : c}</Tag> : "-";
      },
    },
    {
      title: "策略类型", width: 100,
      render: () => <Tag color="blue">用户画像</Tag>,
    },
    {
      title: "创建时间", width: 180, ellipsis: true,
      render: (_: unknown, r: ProfileItem) => (r.metadata?.created_at as string) || "-",
    },
    {
      title: "操作", width: 140,
      render: (_: unknown, r: ProfileItem) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => setDetailId(r.id)}>详情</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.id)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <>
      {!currentProductId && <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />}
      <Alert type="info" showIcon message="画像的编辑/删除复用通用 /memories/{id} 接口" style={{ marginBottom: 16 }} />
      <Form layout="inline" style={{ marginBottom: 16 }} onFinish={() => { /* queryKey 含 userId 自动触发 */ }}>
        <Form.Item label="用户ID">
          <Input
            placeholder="输入用户ID"
            value={userId}
            onChange={(e) => setUserId(e.target.value)}
            style={{ width: 240 }}
            allowClear
          />
        </Form.Item>
      </Form>
      <Table<ProfileItem>
        rowKey="id"
        columns={columns}
        dataSource={list}
        loading={isFetching}
        pagination={{ pageSize: 10, showSizeChanger: true, showTotal: (t) => `共 ${t} 条` }}
        scroll={{ x: "max-content" }}
        size="middle"
      />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </>
  );
}

// ============ 会话摘要 Tab(客户端分页,需指定 user_id) ============

interface SummaryItem {
  id: string;
  memory: string;
  section?: string;
  metadata?: Record<string, unknown>;
}

function SummaryListTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const queryClient = useQueryClient();
  const { message } = App.useApp();
  const [userId, setUserId] = useState("");
  const [runId, setRunId] = useState("");
  const [detailId, setDetailId] = useState<string | null>(null);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "memories-summary-tab", userId, runId],
    queryFn: () => getSummary({ user_id: userId, run_id: runId || undefined, top_k: 200 }),
    enabled: !!currentProductId && !!userId,
  });
  const list = ((data as { results?: SummaryItem[] })?.results) ?? [];

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteMemory(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "memories-summary-tab", userId, runId] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<SummaryItem> = [
    { title: "记忆ID", dataIndex: "id", width: 200, ellipsis: true },
    { title: "记忆内容", dataIndex: "memory", ellipsis: true },
    {
      title: "用户ID", width: 120, ellipsis: true,
      render: (_: unknown, r: SummaryItem) => (r.metadata?.user_id as string) || "-",
    },
    {
      title: "会话ID", width: 140, ellipsis: true,
      render: (_: unknown, r: SummaryItem) => (r.metadata?.run_id as string) || "-",
    },
    { title: "章节", dataIndex: "section", width: 120, render: (s?: string) => (s ? <Tag>{s}</Tag> : "-") },
    { title: "策略类型", width: 100, render: () => <Tag color="blue">会话摘要</Tag> },
    {
      title: "创建时间", width: 180, ellipsis: true,
      render: (_: unknown, r: SummaryItem) => (r.metadata?.created_at as string) || "-",
    },
    {
      title: "操作", width: 140,
      render: (_: unknown, r: SummaryItem) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => setDetailId(r.id)}>详情</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.id)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <>
      {!currentProductId && <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      }
      <Alert type="info" showIcon message="摘要的编辑/删除复用通用 /memories/{id} 接口" style={{ marginBottom: 16 }} />
      <Form layout="inline" style={{ marginBottom: 16 }}>
        <Form.Item label="用户ID">
          <Input placeholder="输入用户ID" value={userId} onChange={(e) => setUserId(e.target.value)} style={{ width: 220 }} allowClear />
        </Form.Item>
        <Form.Item label="会话ID">
          <Input placeholder="会话ID(可选)" value={runId} onChange={(e) => setRunId(e.target.value)} style={{ width: 220 }} allowClear />
        </Form.Item>
      </Form>
      <Table<SummaryItem>
        rowKey="id"
        columns={columns}
        dataSource={list}
        loading={isFetching}
        pagination={{ pageSize: 10, showSizeChanger: true, showTotal: (t) => `共 ${t} 条` }}
        scroll={{ x: "max-content" }}
        size="middle"
      />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </>
  );
}
