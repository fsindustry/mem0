import { useState } from "react";
import { Form, Input, Select, Switch, Button, Table, Tag, Drawer, Space, Statistic, Card, Row, Col } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import GuardedSection from "@/components/GuardedSection";
import { listTraces, traceOverview, getTraceDetail } from "@/api/trace";
import { useAuthStore } from "@/stores/auth";

interface TraceSummary {
  trace_id: string;
  request_id?: string;
  operation?: string;
  status?: string;
  start_at?: string;
  duration_ms?: number;
  span_count?: number;
  error_span_count?: number;
  [k: string]: unknown;
}

export default function TraceTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [filters, setFilters] = useState<{
    operation?: string;
    status?: string;
    only_errors?: boolean;
    trace_id?: string;
    request_id?: string;
  }>({});
  const [page, setPage] = useState(1);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "traces", filters, page],
    queryFn: () => listTraces({ filters, sort_order: "desc" }, { page, page_size: 20 }),
    enabled: !!currentProductId,
  });
  const traceData = (data as { results?: TraceSummary[]; count?: number }) ?? {};

  const { data: overview } = useQuery({
    queryKey: [currentProductId, "trace-overview", filters],
    queryFn: () => traceOverview({}),
    enabled: !!currentProductId,
  });
  const ov = (overview as { summary?: { trace_count?: number; success_count?: number; failure_count?: number; success_rate?: number } })?.summary ?? {};

  const columns: ColumnsType<TraceSummary> = [
    { title: "trace_id", dataIndex: "trace_id", width: 220, ellipsis: true },
    { title: "operation", dataIndex: "operation", width: 100, render: (o) => <Tag>{o}</Tag> },
    { title: "status", dataIndex: "status", width: 110, render: (s) => <Tag color={s === "SUCCEEDED" ? "green" : s === "FAILED" ? "red" : "blue"}>{s}</Tag> },
    { title: "request_id", dataIndex: "request_id", width: 160, ellipsis: true },
    { title: "start_at", dataIndex: "start_at", width: 180 },
    { title: "duration_ms", dataIndex: "duration_ms", width: 100 },
    { title: "spans", dataIndex: "span_count", width: 80 },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: TraceSummary) => (
        <a onClick={() => setDetailId(r.trace_id)}>详情</a>
      ),
    },
  ];

  return (
    <GuardedSection
      queryKey={[currentProductId, "trace-types"]}
      queryFn={() => import("@/api/trace").then((m) => m.traceTypes())}
      disabledMessage="链路追踪默认未开启(TRACE_ENABLED=false)"
      enabled={!!currentProductId}
    >
      {() => (
      <div>
        <Row gutter={16} style={{ marginBottom: 16 }}>
          <Col span={6}><Card><Statistic title="Trace 总数" value={ov.trace_count ?? 0} /></Card></Col>
          <Col span={6}><Card><Statistic title="成功" value={ov.success_count ?? 0} /></Card></Col>
          <Col span={6}><Card><Statistic title="失败" value={ov.failure_count ?? 0} valueStyle={{ color: "#cf1322" }} /></Card></Col>
          <Col span={6}><Card><Statistic title="成功率" value={ov.success_rate != null ? (ov.success_rate * 100).toFixed(1) + "%" : "-"} /></Card></Col>
        </Row>

        <Form
          form={form}
          layout="inline"
          style={{ marginBottom: 16 }}
          onFinish={(v) => setFilters(v)}
        >
          <Form.Item name="operation" label="operation">
            <Select allowClear style={{ width: 140 }} options={[
              { label: "add", value: "add" },
              { label: "search", value: "search" },
              { label: "update", value: "update" },
              { label: "delete", value: "delete" },
              { label: "profile", value: "profile" },
              { label: "summary", value: "summary" },
            ]} />
          </Form.Item>
          <Form.Item name="status" label="status">
            <Select allowClear style={{ width: 140 }} options={[
              { label: "PROCESSING", value: "PROCESSING" },
              { label: "SUCCEEDED", value: "SUCCEEDED" },
              { label: "FAILED", value: "FAILED" },
            ]} />
          </Form.Item>
          <Form.Item name="only_errors" label="仅错误" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="trace_id" label="trace_id">
            <Input allowClear style={{ width: 180 }} />
          </Form.Item>
          <Form.Item name="request_id" label="request_id">
            <Input allowClear style={{ width: 160 }} />
          </Form.Item>
          <Form.Item><Button type="primary" htmlType="submit">筛选</Button></Form.Item>
        </Form>

        <Table<TraceSummary>
          rowKey="trace_id"
          columns={columns}
          dataSource={traceData.results ?? []}
          loading={isFetching}
          pagination={{ current: page, pageSize: 20, total: traceData.count ?? 0, onChange: setPage }}
          scroll={{ x: "max-content" }}
        />

        <TraceDetailDrawer traceId={detailId} onClose={() => setDetailId(null)} />
      </div>
      )}
    </GuardedSection>
  );
}

function TraceDetailDrawer({
  traceId,
  onClose,
}: {
  traceId: string | null;
  onClose: () => void;
}) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "trace-detail", traceId],
    queryFn: () => getTraceDetail(traceId!, { span_page_size: 50 }),
    enabled: !!traceId,
  });
  return (
    <Drawer title="Trace 详情" open={!!traceId} onClose={onClose} width={720} loading={isFetching}>
      <Space direction="vertical" style={{ width: "100%" }}>
        <pre style={{ fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
          {JSON.stringify(data, null, 2)}
        </pre>
      </Space>
    </Drawer>
  );
}
