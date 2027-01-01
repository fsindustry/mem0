import { useState } from "react";
import { Table, Button, Tag, Space, Input, App } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import { listFailures, retryFailure, deleteFailure, deleteFailuresByStatus, compensate, type ExtractionFailure } from "@/api/extraction";

export default function ExtractionPage() {
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState<string | undefined>(undefined);

  const { data, isFetching } = useQuery({
    queryKey: ["extraction-failures", statusFilter],
    queryFn: () => listFailures({ status: statusFilter, limit: 200 }),
  });

  const retryMutation = useMutation({
    mutationFn: (id: string) => retryFailure(id),
    onSuccess: () => {
      message.success("已重置为 PENDING");
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("重试失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteFailure(id),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("删除失败"),
  });

  const batchDeleteMutation = useMutation({
    mutationFn: (status: string) => deleteFailuresByStatus(status),
    onSuccess: (d) => {
      message.success(`清理 ${d.deleted} 条`);
      queryClient.invalidateQueries({ queryKey: ["extraction-failures"] });
    },
    onError: () => message.error("批量清理失败"),
  });

  const compensateMutation = useMutation({
    mutationFn: () => compensate(),
    onSuccess: () => message.success("补偿扫描已触发"),
    onError: () => message.error("触发失败"),
  });

  const columns: ColumnsType<ExtractionFailure> = [
    { title: "id", dataIndex: "failure_id", width: 180, ellipsis: true },
    { title: "episode_id", dataIndex: "episode_id", width: 180, ellipsis: true },
    { title: "strategy_id", dataIndex: "strategy_id", width: 140, ellipsis: true },
    { title: "stage", dataIndex: "stage", width: 100 },
    { title: "status", dataIndex: "status", width: 100, render: (s) => <Tag>{s}</Tag> },
    { title: "error_msg", dataIndex: "error_msg", ellipsis: true, width: 240 },
    {
      title: "操作",
      width: 140,
      render: (_: unknown, r: ExtractionFailure) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => retryMutation.mutate(r.failure_id!)}>重试</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.failure_id!)} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <PageContainer title="抽取补偿">
      <Space style={{ marginBottom: 16 }}>
        <Input
          placeholder="按 status 筛选"
          value={statusFilter ?? ""}
          onChange={(e) => setStatusFilter(e.target.value || undefined)}
          style={{ width: 160 }}
        />
        <ConfirmButton
          title="确认清理该状态的所有终态失败记录?"
          onConfirm={() => statusFilter && batchDeleteMutation.mutate(statusFilter)}
          type="default"
        >
          批量清理(按状态)
        </ConfirmButton>
        <Button onClick={() => compensateMutation.mutate()} loading={compensateMutation.isPending}>执行补偿扫描</Button>
      </Space>
      <Table<ExtractionFailure>
        rowKey="failure_id"
        columns={columns}
        dataSource={data?.results ?? []}
        loading={isFetching}
        pagination={{ pageSize: 20, showSizeChanger: true }}
        scroll={{ x: "max-content" }}
      />
    </PageContainer>
  );
}
