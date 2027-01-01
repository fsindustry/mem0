import { Collapse, Typography, theme } from "antd";
import type { ReactNode } from "react";

const { Text } = Typography;

interface JsonBlockProps {
  value: unknown;
  /** 折叠面板标题,默认"详情" */
  label?: string;
  /** 默认展开 */
  defaultOpen?: boolean;
}

/** 轻量 JSON 展示(Collapse + pre),用于 metadata/history/span 详情。 */
export default function JsonBlock({
  value,
  label = "详情",
  defaultOpen = false,
}: JsonBlockProps) {
  const { token } = theme.useToken();
  let text: string;
  if (typeof value === "string") {
    try {
      text = JSON.stringify(JSON.parse(value), null, 2);
    } catch {
      text = value;
    }
  } else {
    text = JSON.stringify(value, null, 2);
  }

  const panel: ReactNode = (
    <pre
      style={{
        margin: 0,
        fontSize: 12,
        whiteSpace: "pre-wrap",
        wordBreak: "break-all",
        background: token.colorFillTertiary,
        padding: 12,
        borderRadius: 6,
      }}
    >
      {text}
    </pre>
  );

  return (
    <Collapse
      defaultActiveKey={defaultOpen ? ["1"] : []}
      items={[{ key: "1", label: <Text type="secondary">{label}</Text>, children: panel }]}
    />
  );
}
