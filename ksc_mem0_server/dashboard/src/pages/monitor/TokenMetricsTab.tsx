import { useState } from "react";
import { Card, Statistic, Space, Table, Tag, Drawer, Alert, Row, Col } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import TimeRangePicker, { type TimeRangeValue } from "@/components/TimeRangePicker";
import ChartCard from "@/components/ChartCard";
import {
  tokenSummary,
  tokenTrend,
  tokenCalls,
  getCall,
  tokenSelfCheck,
} from "@/api/tokenMetrics";
import { useAuthStore } from "@/stores/auth";

interface CallItem {
  request_id?: string;
  occurred_at?: string;
  model?: string;
  call_kind?: string;
  call_count?: number;
  [k: string]: unknown;
}

export default function TokenMetricsTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [range, setRange] = useState<TimeRangeValue>({ range: "24h", bucket: "1h" });
  const [callDetailId, setCallDetailId] = useState<string | null>(null);

  const filterBody = {
    range: range.range,
    start: range.start,
    end: range.end,
    bucket: range.bucket,
  };

  const { data: selfCheck } = useQuery({
    queryKey: [currentProductId, "token-self-check"],
    queryFn: tokenSelfCheck,
  });

  const { data: summary, isFetching: sumLoading } = useQuery({
    queryKey: [currentProductId, "token-summary", filterBody],
    queryFn: () => tokenSummary(filterBody),
  });

  const { data: trend } = useQuery({
    queryKey: [currentProductId, "token-trend", filterBody],
    queryFn: () => tokenTrend(filterBody),
  });

  const [callsPage, setCallsPage] = useState(1);
  const { data: calls } = useQuery({
    queryKey: [currentProductId, "token-calls", filterBody, callsPage],
    queryFn: () => tokenCalls({ ...filterBody, page: callsPage, page_size: 20 }),
  });

  const trendData = (trend?.points ?? []).map((p) => p as Record<string, number | string>);

  const callColumns: ColumnsType<CallItem> = [
    { title: "request_id", dataIndex: "request_id", width: 200, ellipsis: true },
    { title: "时间", dataIndex: "occurred_at", width: 180 },
    { title: "model", dataIndex: "model", width: 160, ellipsis: true },
    { title: "kind", dataIndex: "call_kind", width: 100, render: (k) => <Tag>{k}</Tag> },
    { title: "调用数", dataIndex: "call_count", width: 80 },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: CallItem) =>
        r.request_id ? (
          <a onClick={() => r.request_id && setCallDetailId(r.request_id)}>详情</a>
        ) : null,
    },
  ];

  return (
    <div>
      {selfCheck && !selfCheck.enabled && (
        <Alert
          type="warning"
          showIcon
          message="Token 计量未启用(TOKEN_METRICS_ENABLED=false)"
          style={{ marginBottom: 16 }}
        />
      )}
      <TimeRangePicker value={range} onChange={setRange} showBucket />
      <Space direction="vertical" size={16} style={{ width: "100%", marginTop: 16 }}>
        <Row gutter={16}>
          <Col span={4}>
            <Card>
              <Statistic
                title="Chat 调用"
                value={summary?.chat.call_count ?? 0}
                loading={sumLoading}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card>
              <Statistic
                title="Chat 输出 tokens"
                value={summary?.chat.output_tokens ?? 0}
                loading={sumLoading}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card>
              <Statistic
                title="Embedding 调用"
                value={summary?.embedding.call_count ?? 0}
                loading={sumLoading}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card>
              <Statistic
                title="Embedding tokens"
                value={summary?.embedding.input_tokens ?? 0}
                loading={sumLoading}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card>
              <Statistic
                title="错误数"
                value={summary?.totals.error_count ?? 0}
                loading={sumLoading}
                valueStyle={{ color: "#cf1322" }}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card>
              <Statistic
                title="总调用"
                value={summary?.totals.call_count ?? 0}
                loading={sumLoading}
              />
            </Card>
          </Col>
        </Row>

        <ChartCard
          title="Token 趋势"
          data={trendData}
          xKey="ts"
          series={[
            { key: "input_tokens", name: "输入" },
            { key: "output_tokens", name: "输出" },
          ]}
        />

        <Card title="调用明细">
          <Table<CallItem>
            rowKey="request_id"
            columns={callColumns}
            dataSource={(calls?.items ?? []) as CallItem[]}
            pagination={{
              current: callsPage,
              pageSize: 20,
              total: calls?.total ?? 0,
              onChange: setCallsPage,
            }}
            scroll={{ x: "max-content" }}
          />
        </Card>
      </Space>

      <CallDetailDrawer requestId={callDetailId} onClose={() => setCallDetailId(null)} />
    </div>
  );
}

function CallDetailDrawer({
  requestId,
  onClose,
}: {
  requestId: string | null;
  onClose: () => void;
}) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "call-detail", requestId],
    queryFn: () => getCall(requestId!),
    enabled: !!requestId,
  });
  return (
    <Drawer
      title="调用详情"
      open={!!requestId}
      onClose={onClose}
      width={640}
      loading={isFetching}
    >
      <pre style={{ fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
        {JSON.stringify(data, null, 2)}
      </pre>
    </Drawer>
  );
}
