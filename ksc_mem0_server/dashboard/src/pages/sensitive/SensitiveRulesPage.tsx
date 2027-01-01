import { Card, Switch, Button, Table, Tag, Space, App } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import GuardedSection from "@/components/GuardedSection";
import {
  getSensitiveConfig,
  updateSensitiveConfig,
  listSensitiveRules,
  updateSensitiveRules,
  reloadSensitiveCache,
  type SensitiveRule,
} from "@/api/sensitive";
import { useAuthStore } from "@/stores/auth";

export default function SensitiveRulesPage() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { message } = App.useApp();
  const queryClient = useQueryClient();

  const { data: config } = useQuery({
    queryKey: [currentProductId, "sensitive-config"],
    queryFn: getSensitiveConfig,
    enabled: !!currentProductId,
  });
  const enabled = (config as { status?: number })?.status === 1;

  const configMutation = useMutation({
    mutationFn: (status: number) => updateSensitiveConfig({ status }),
    onSuccess: () => {
      message.success("已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "sensitive-config"] });
    },
    onError: () => message.error("更新失败"),
  });

  const reloadMutation = useMutation({
    mutationFn: () => reloadSensitiveCache(),
    onSuccess: () => message.success("已重载"),
    onError: () => message.error("重载失败"),
  });

  const { data: rulesResp } = useQuery({
    queryKey: [currentProductId, "sensitive-rules"],
    queryFn: listSensitiveRules,
    enabled: !!currentProductId && enabled,
  });
  const rules = rulesResp?.results ?? [];

  const ruleStatusMutation = useMutation({
    mutationFn: (body: Array<{ rule_id: string; status: number }>) => updateSensitiveRules(body),
    onSuccess: () => {
      message.success("已更新");
      queryClient.invalidateQueries({ queryKey: [currentProductId, "sensitive-rules"] });
    },
    onError: () => message.error("更新失败"),
  });

  const ruleColumns: ColumnsType<SensitiveRule> = [
    { title: "rule_id", dataIndex: "rule_id", width: 120 },
    { title: "name", dataIndex: "name", width: 160 },
    { title: "kind", dataIndex: "kind", width: 100 },
    { title: "coverage", dataIndex: "coverage", width: 120 },
    { title: "group_level", dataIndex: "group_level", width: 120, render: (g) => (g ? <Tag>{g}</Tag> : "-") },
    { title: "description", dataIndex: "description", ellipsis: true },
    {
      title: "状态",
      dataIndex: "status",
      width: 100,
      render: (s: number, r: SensitiveRule) => (
        <Switch
          checked={s === 1}
          onChange={(checked) => ruleStatusMutation.mutate([{ rule_id: r.rule_id, status: checked ? 1 : 0 }])}
        />
      ),
    },
  ];

  return (
    <PageContainer title="敏感词规则设置">
      <GuardedSection
        queryKey={[currentProductId, "sensitive-config"]}
        queryFn={getSensitiveConfig}
        disabledMessage="脱敏功能默认关闭(SENSITIVE_FILTER_ENABLED=false)"
        enabled={!!currentProductId}
      >
        {() => (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Card title="脱敏开关">
              <Space>
                <span>当前状态:</span>
                <Switch checked={enabled} loading={configMutation.isPending} onChange={(c) => configMutation.mutate(c ? 1 : 0)} />
                <Button onClick={() => reloadMutation.mutate()} loading={reloadMutation.isPending}>重载缓存</Button>
              </Space>
            </Card>
            {enabled && (
              <Card title="规则列表">
                <Table<SensitiveRule>
                  rowKey="rule_id"
                  columns={ruleColumns}
                  dataSource={rules}
                  pagination={false}
                  scroll={{ x: "max-content" }}
                  size="small"
                />
              </Card>
            )}
          </Space>
        )}
      </GuardedSection>
    </PageContainer>
  );
}
