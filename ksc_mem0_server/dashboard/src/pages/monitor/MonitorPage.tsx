import { Tabs } from "antd";
import PageContainer from "@/components/PageContainer";
import TokenMetricsTab from "./TokenMetricsTab";
import MetricsTab from "@/pages/metrics/MetricsTab";
import TraceTab from "@/pages/trace/TraceTab";

export default function MonitorPage() {
  return (
    <PageContainer title="用量监控">
      <Tabs
        items={[
          { key: "token", label: "Token 用量", children: <TokenMetricsTab /> },
          { key: "metrics", label: "时序指标", children: <MetricsTab /> },
          { key: "trace", label: "链路追踪", children: <TraceTab /> },
        ]}
      />
    </PageContainer>
  );
}
