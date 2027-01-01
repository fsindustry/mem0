import { useState } from "react";
import { Button, Form, Input, Space, App, Alert, Table, Tag, Tooltip, Dropdown, Checkbox, DatePicker } from "antd";
import type { ColumnsType, ColumnType } from "antd/es/table";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import MemoryFormModal from "./MemoryFormModal";
import MemoryDetailDrawer from "./MemoryDetailDrawer";
import { listMemories, deleteMemory, type MemoryItem, type ListMemoriesParams } from "@/api/memories";
import { useAuthStore } from "@/stores/auth";
import { ReloadOutlined, DownloadOutlined, SettingOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { typeLabel } from "@/utils/memoryLabels";

const { RangePicker } = DatePicker;

// 全部可选列定义(术语统一:user_id→用户ID, agent_id→Agent ID, run_id→会话ID)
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

  // 分页状态(本地管,因本页直接用 Table + useQuery 而非 ResourceTable)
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

  // 列渲染映射
  const renderCell = (key: ColKey): ColumnType<MemoryItem> => {
    switch (key) {
      case "memory":
        return {
          title: "记忆内容",
          dataIndex: "memory",
          ellipsis: { showTitle: false },
          width: 320,
          render: (text: string) => <span title={text} style={{ wordBreak: "break-all" }}>{text}</span>,
        };
      case "user_id":
        return { title: "用户ID", dataIndex: "user_id", width: 140, ellipsis: true };
      case "agent_id":
        return { title: "Agent ID", dataIndex: "agent_id", width: 140, ellipsis: true };
      case "run_id":
        return { title: "会话ID", dataIndex: "run_id", width: 140, ellipsis: true };
      case "strategy_type":
        return {
          title: "策略类型",
          dataIndex: "strategy_type",
          width: 100,
          render: (t?: string) => (t ? <Tag color="blue">{typeLabel(t)}</Tag> : "-"),
        };
      case "strategy_name":
        return { title: "策略名称", dataIndex: "strategy_name", width: 120, ellipsis: true, render: (t?: string) => t || "-" };
      case "strategy_id":
        return { title: "策略ID", dataIndex: "strategy_id", width: 140, ellipsis: true, render: (t?: string) => t || "-" };
      case "created_at":
        return { title: "创建时间", dataIndex: "created_at", width: 180, ellipsis: true, render: (t?: string) => t || "-" };
      case "id":
        return { title: "记忆ID", dataIndex: "id", width: 200, ellipsis: true };
      default:
        return { title: key, dataIndex: key };
    }
  };

  const columns: ColumnsType<MemoryItem> = [
    ...ALL_COLUMNS.filter((c) => visibleCols.includes(c.key)).map((c) => renderCell(c.key)),
    {
      title: "操作",
      width: 80,
      fixed: "right" as const,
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

  const resetFilters = () => {
    filterForm.resetFields();
    setFilters({});
    setPage(1);
  };

  const refresh = () => queryClient.invalidateQueries({ queryKey: [currentProductId, "memories"] });

  const exportCsv = () => {
    const rows = data?.results ?? [];
    if (!rows.length) {
      message.info("无数据可导出");
      return;
    }
    const cols = ALL_COLUMNS.filter((c) => visibleCols.includes(c.key));
    const header = cols.map((c) => c.label).join(",") + ",操作";
    const lines = rows.map((r) =>
      cols
        .map((c) => {
          const val = c.key === "memory" ? r.memory : (r as unknown as Record<string, unknown>)[c.key];
          return `"${String(val ?? "").replace(/"/g, '""')}"`;
        })
        .join(",") + ",",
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
          setVisibleCols((prev) =>
            e.target.checked ? [...prev, c.key] : prev.filter((k) => k !== c.key),
          );
        }}
      >
        {c.label}
      </Checkbox>
    ),
  }));

  return (
    <PageContainer
      title="记忆列表"
      extra={
        <Space>
          {selectedIds.length > 0 && (
            <ConfirmButton
              title={`确认删除选中的 ${selectedIds.length} 条记忆?`}
              onConfirm={() => batchDeleteMutation.mutate(selectedIds)}
              danger
              loading={batchDeleteMutation.isPending}
            >
              批量删除({selectedIds.length})
            </ConfirmButton>
          )}
          <Button type="primary" onClick={() => setAddOpen(true)}>新增记忆</Button>
        </Space>
      }
    >
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}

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

      <Space style={{ marginBottom: 12 }}>
        <Tooltip title="刷新">
          <Button icon={<ReloadOutlined />} onClick={refresh} loading={isFetching} />
        </Tooltip>
        <Tooltip title="导出当前页为 CSV">
          <Button icon={<DownloadOutlined />} onClick={exportCsv} />
        </Tooltip>
        <Dropdown menu={{ items: colMenuItems }} trigger={["click"]}>
          <Tooltip title="选择展示列">
            <Button icon={<SettingOutlined />}>列</Button>
          </Tooltip>
        </Dropdown>
      </Space>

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
          current: page,
          pageSize,
          total: data?.count ?? 0,
          showSizeChanger: true,
          showTotal: (t) => `共 ${t} 条`,
          onChange: (p, ps) => { setPage(p); setPageSize(ps); },
        }}
        scroll={{ x: "max-content" }}
        size="middle"
      />

      <MemoryFormModal open={addOpen} onClose={() => setAddOpen(false)} />
      <MemoryDetailDrawer memoryId={detailId} onClose={() => setDetailId(null)} />
    </PageContainer>
  );
}
