import { useState } from "react";
import { Space, Alert, Select } from "antd";
import { useQuery } from "@tanstack/react-query";
import ChartCard from "@/components/ChartCard";
import {
  tokenMetricsApi,
  accessMetricsApi,
  storageMetricsApi,
  defaultRange,
  type MetricResponse,
  type MetricResult,
} from "@/api/metrics";
import { useAuthStore } from "@/stores/auth";

const GRANULARITY_OPTIONS = [
  { label: "自动", value: "" },
  { label: "10 分钟", value: "10m" },
  { label: "1 小时", value: "1h" },
  { label: "1 天", value: "1d" },
];

/** 把 Prometheus 风格 {metric, values:[[ts,val]]} 转为图表数据 + 多 series。 */
function toChartData(
  resp: MetricResponse | undefined,
): { data: Array<Record<string, number | string>>; series: Array<{ key: string; name: string }> } {
  if (!resp?.data?.result?.length) return { data: [], series: [] };
  const results = resp.data.result;
  // 以时间戳为 x 轴,每个 result 一条 series(用 metric labels 区分)
  const tsSet = new Set<string>();
  const seriesData: Record<string, Record<string, number | string>> = {};
  const seriesKeys: string[] = [];
  results.forEach((r: MetricResult, idx) => {
    const label =
      r.metric.model_name || r.metric.operation || r.metric.model_type || `series-${idx}`;
    seriesKeys.push(label);
    r.values.forEach(([ts, val]) => {
      tsSet.add(ts);
      if (!seriesData[ts]) seriesData[ts] = { ts };
      seriesData[ts][label] = Number(val);
    });
  });
  const data = Array.from(tsSet)
    .sort()
    .map((ts) => seriesData[ts]);
  return { data, series: seriesKeys.map((k) => ({ key: k, name: k })) };
}

export default function MetricsTab() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [range] = useState(defaultRange());
  const [granularity, setGranularity] = useState("");

  const params = { ...range, granularity: granularity || undefined };
  const { data: tokenData } = useQuery({
    queryKey: [currentProductId, "metrics-token", params],
    queryFn: () => tokenMetricsApi(params),
  });
  const { data: accessData } = useQuery({
    queryKey: [currentProductId, "metrics-access", params],
    queryFn: () => accessMetricsApi(params),
  });
  const { data: storageData } = useQuery({
    queryKey: [currentProductId, "metrics-storage", params],
    queryFn: () => storageMetricsApi(params),
  });

  const tokenChart = toChartData(tokenData);
  const accessChart = toChartData(accessData);
  const storageChart = toChartData(storageData);

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <Select
          value={granularity}
          onChange={setGranularity}
          options={GRANULARITY_OPTIONS}
          style={{ width: 140 }}
        />
      </Space>
      {(tokenData?.warnings?.length || accessData?.warnings?.length || storageData?.warnings?.length) && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message={[...(tokenData?.warnings ?? []), ...(accessData?.warnings ?? [])].join("; ")}
        />
      )}
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <ChartCard title="Token 用量趋势" data={tokenChart.data} xKey="ts" series={tokenChart.series} />
        <ChartCard title="API 调用量趋势" data={accessChart.data} xKey="ts" series={accessChart.series} />
        <ChartCard title="存储用量趋势" data={storageChart.data} xKey="ts" series={storageChart.series} />
      </Space>
    </div>
  );
}
