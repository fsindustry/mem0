import { useState } from "react";
import { Button, Input, Table, Space, Alert, Empty, App, Drawer, Descriptions } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import ConfirmButton from "@/components/ConfirmButton";
import SpacePicker from "@/components/SpacePicker";
import { listRules, createRule, deleteRule, type SharedRule } from "@/api/sharedSpaces";
import { useAuthStore } from "@/stores/auth";

const { TextArea } = Input;

export default function SharedRulesPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();
  const [spaceId, setSpaceId] = useState<string | null>(null);
  const [content, setContent] = useState("");
  const [detail, setDetail] = useState<SharedRule | null>(null);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "shared-rules-list", spaceId],
    queryFn: () => listRules(spaceId!),
    enabled: !!spaceId,
  });

  const createMutation = useMutation({
    mutationFn: () => createRule(spaceId!, content),
    onSuccess: () => {
      message.success("已添加");
      setContent("");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "shared-rules-list", spaceId] });
    },
    onError: () => message.error("添加失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (ruleId: string) => deleteRule(spaceId!, ruleId),
    onSuccess: () => {
      message.success("已删除");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "shared-rules-list", spaceId] });
    },
    onError: () => message.error("删除失败"),
  });

  const columns: ColumnsType<SharedRule> = [
    { title: "rule_id", dataIndex: "rule_id", width: 200, ellipsis: true },
    { title: "content", dataIndex: "content", ellipsis: true },
    {
      title: "操作",
      width: 120,
      render: (_: unknown, r: SharedRule) => (
        <Space size={0}>
          <Button type="link" size="small" onClick={() => setDetail(r)}>详情</Button>
          <ConfirmButton title="确认删除?" onConfirm={() => deleteMutation.mutate(r.rule_id ?? r.id ?? "")} danger>删除</ConfirmButton>
        </Space>
      ),
    },
  ];

  return (
    <PageContainer title="共享规则管理">
      {!currentProductId && (
        <Alert type="info" showIcon message="请先在顶部选择产品" style={{ marginBottom: 16 }} />
      )}
      <SpacePicker value={spaceId} onChange={setSpaceId} />
      {spaceId && (
        <div style={{ marginTop: 16, marginBottom: 16 }}>
          <Space>
            <TextArea
              value={content}
              onChange={(e) => setContent(e.target.value)}
              placeholder="规则内容"
              style={{ width: 500 }}
              rows={2}
            />
            <Button type="primary" disabled={!content} loading={createMutation.isPending} onClick={() => createMutation.mutate()}>
              添加规则
            </Button>
          </Space>
        </div>
      )}
      {spaceId ? (
        <Table<SharedRule>
          rowKey={(r) => r.rule_id ?? r.id ?? ""}
          columns={columns}
          dataSource={data?.results ?? []}
          loading={isFetching}
          pagination={{ pageSize: 20, showSizeChanger: true }}
          scroll={{ x: "max-content" }}
          size="middle"
        />
      ) : (
        <Empty description="请先选择共享空间" />
      )}

      <Drawer title="规则详情" open={!!detail} onClose={() => setDetail(null)} width={520}>
        {detail && (
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="rule_id">{detail.rule_id ?? detail.id}</Descriptions.Item>
            <Descriptions.Item label="content">{detail.content}</Descriptions.Item>
          </Descriptions>
        )}
      </Drawer>
    </PageContainer>
  );
}
