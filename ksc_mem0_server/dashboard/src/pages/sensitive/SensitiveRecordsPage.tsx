import { useState } from "react";
import { Card, Table, Tag, Input, Drawer, Space, Empty } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import GuardedSection from "@/components/GuardedSection";
import JsonBlock from "@/components/JsonBlock";
import { getSensitiveConfig, listSensitiveRecords, getSensitiveRecord } from "@/api/sensitive";
import { useAuthStore } from "@/stores/auth";

export default function SensitiveRecordsPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [statusFilter, setStatusFilter] = useState<string | undefined>();
  const [sourceFilter, setSourceFilter] = useState<string | undefined>();
  const [detailId, setDetailId] = useState<string | null>(null);

  const { data: config } = useQuery({
    queryKey: [currentProductId, "sensitive-config"],
    queryFn: getSensitiveConfig,
    enabled: !!currentProductId,
  });
  const enabled = (config as { status?: number })?.status === 1;

  const { data: records } = useQuery({
    queryKey: [currentProductId, "sensitive-records", statusFilter, sourceFilter],
    queryFn: () => listSensitiveRecords({ page: 1, page_size: 50, status: statusFilter, source: sourceFilter }),
    enabled: !!currentProductId && enabled,
  });

  const { data: detail, isFetching: detailLoading } = useQuery({
    queryKey: [currentProductId, "sensitive-record", detailId],
    queryFn: () => getSensitiveRecord(detailId!),
    enabled: !!detailId,
  });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const recordColumns: ColumnsType<any> = [
    { title: "source_label", dataIndex: "source_label", width: 160, ellipsis: true },
    { title: "status", dataIndex: "status", width: 100, render: (s: unknown) => <Tag color={s === "FILTERED" ? "warning" : "error"}>{String(s)}</Tag> },
    { title: "source", dataIndex: "source", width: 100 },
    { title: "total_hits", dataIndex: "total_hits", width: 100 },
    { title: "context_summary", dataIndex: "context_summary", ellipsis: true },
    { title: "created_at", dataIndex: "created_at", width: 180 },
    {
      title: "操作",
      width: 80,
      render: (_: unknown, r: { record_id?: string; id?: string }) => (
        <a onClick={() => setDetailId(r.record_id ?? r.id ?? null)}>详情</a>
      ),
    },
  ];

  return (
    <PageContainer title="敏感词过滤记录">
      <GuardedSection
        queryKey={[currentProductId, "sensitive-config"]}
        queryFn={getSensitiveConfig}
        disabledMessage="脱敏功能默认关闭(SENSITIVE_FILTER_ENABLED=false)"
        enabled={!!currentProductId}
      >
        {() => (
          <Card
            title="脱敏记录"
            extra={
              <Space>
                <Input
                  placeholder="按 status 筛选"
                  value={statusFilter ?? ""}
                  onChange={(e) => setStatusFilter(e.target.value || undefined)}
                  style={{ width: 160 }}
                  allowClear
                />
                <Input
                  placeholder="按 source 筛选"
                  value={sourceFilter ?? ""}
                  onChange={(e) => setSourceFilter(e.target.value || undefined)}
                  style={{ width: 160 }}
                  allowClear
                />
              </Space>
            }
          >
            {enabled ? (
              // eslint-disable-next-line @typescript-eslint/no-explicit-any
              <Table<any>
                rowKey={(r) => String(r?.record_id ?? r?.id ?? Math.random())}
                columns={recordColumns}
                dataSource={records?.items ?? []}
                pagination={{ pageSize: 20, showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                size="small"
              />
            ) : (
              <Empty description="脱敏功能未开启,无记录" />
            )}
          </Card>
        )}
      </GuardedSection>

      <Drawer title="过滤记录详情" open={!!detailId} onClose={() => setDetailId(null)} width={640} loading={detailLoading}>
        {detail != null && <JsonBlock value={detail} label="完整记录" defaultOpen />}
      </Drawer>
    </PageContainer>
  );
}
