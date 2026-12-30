import { Tabs } from "antd";
import PageContainer from "@/components/PageContainer";
import TokenMetricsTab from "./TokenMetricsTab";
import MetricsTab from "@/pages/metrics/MetricsTab";
import TraceTab from "@/pages/trace/TraceTab";
import SensitiveTab from "@/pages/sensitive/SensitiveTab";

export default function MonitorPage() {
  return (
    <PageContainer title="用量监控">
      <Tabs
        items={[
          { key: "token", label: "Token 用量", children: <TokenMetricsTab /> },
          { key: "metrics", label: "时序指标", children: <MetricsTab /> },
          { key: "trace", label: "链路追踪", children: <TraceTab /> },
          { key: "sensitive", label: "脱敏管理", children: <SensitiveTab /> },
        ]}
      />
    </PageContainer>
  );
}
