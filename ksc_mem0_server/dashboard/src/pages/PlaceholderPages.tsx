import { Card, Empty, Typography } from "antd";

const { Text } = Typography;

/** P0 占位页面:各功能模块入口,后续 P1-P4 填充。 */
export function PlaceholderPage({ title, hint }: { title: string; hint: string }) {
  return (
    <Card title={title}>
      <Empty description={<Text type="secondary">{hint}</Text>} />
    </Card>
  );
}

export const MemoriesPage = () => (
  <PlaceholderPage title="记忆管理" hint="P1:事实记忆列表/详情/检索/编辑(P0 占位)" />
);
export const SessionsPage = () => (
  <PlaceholderPage title="会话回溯" hint="P1:会话列表/消息/关联记忆(P0 占位)" />
);
export const StrategiesPage = () => (
  <PlaceholderPage title="策略配置" hint="P2:策略 CRUD + 相关性字段(P0 占位)" />
);
export const ProfilePage = () => (
  <PlaceholderPage title="画像与摘要" hint="P4:画像/摘要/Digests(P0 占位)" />
);
export const SharedPage = () => (
  <PlaceholderPage title="共享空间" hint="P4:空间/成员/规则/共享记忆(P0 占位)" />
);
export const MonitorPage = () => (
  <PlaceholderPage title="用量监控" hint="P3:Token/Access/Trace 监控(P0 占位)" />
);
export const SettingsPage = () => (
  <PlaceholderPage title="系统设置" hint="P2:产品/脱敏/抽取补偿/健康(P0 占位)" />
);
