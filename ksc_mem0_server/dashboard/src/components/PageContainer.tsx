import { Card, Typography, Space } from "antd";
import type { ReactNode } from "react";

const { Title } = Typography;

interface PageContainerProps {
  title: string;
  extra?: ReactNode;
  children: ReactNode;
}

/** 统一页头 + 卡片化内容包裹:Title + 右侧操作区,内容区 Card 阴影。 */
export default function PageContainer({ title, extra, children }: PageContainerProps) {
  return (
    <div>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: 16,
        }}
      >
        <Title level={4} style={{ margin: 0 }}>
          {title}
        </Title>
        {extra && <Space>{extra}</Space>}
      </div>
      <Card className="card-wrap" styles={{ body: { padding: 16 } }}>
        {children}
      </Card>
    </div>
  );
}
