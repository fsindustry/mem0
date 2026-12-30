import { Card, Empty, theme } from "antd";
import {
  ResponsiveContainer,
  LineChart,
  BarChart,
  Line,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
} from "recharts";

export interface ChartSeries {
  key: string;
  name: string;
  color?: string;
}

interface Props {
  title: string;
  data: Array<Record<string, number | string>>;
  xKey: string;
  series: ChartSeries[];
  type?: "line" | "bar";
  height?: number;
}

/** recharts 图表卡片封装(LineChart/BarChart),颜色取 antd theme token。 */
export default function ChartCard({
  title,
  data,
  xKey,
  series,
  type = "line",
  height = 280,
}: Props) {
  const { token } = theme.useToken();
  const palette = [
    token.colorPrimary,
    token.colorSuccess,
    token.colorWarning,
    token.colorError,
    token.colorInfo,
    "#722ed1",
  ];

  if (!data?.length) {
    return (
      <Card title={title}>
        <Empty />
      </Card>
    );
  }

  const Chart = type === "bar" ? BarChart : LineChart;
  const RenderItem = type === "bar" ? Bar : Line;

  return (
    <Card title={title}>
      <ResponsiveContainer width="100%" height={height}>
        <Chart data={data} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
          <CartesianGrid strokeDasharray="3 3" />
          <XAxis dataKey={xKey} fontSize={11} />
          <YAxis fontSize={11} />
          <Tooltip />
          <Legend />
          {series.map((s, i) => (
            <RenderItem
              key={s.key}
              dataKey={s.key}
              name={s.name}
              stroke={s.color ?? palette[i % palette.length]}
              fill={s.color ?? palette[i % palette.length]}
              isAnimationActive={false}
            />
          ))}
        </Chart>
      </ResponsiveContainer>
    </Card>
  );
}
