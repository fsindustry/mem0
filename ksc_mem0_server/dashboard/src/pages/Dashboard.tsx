import { Card, Descriptions, Alert, Typography, Tag } from "antd";
import { useQuery } from "@tanstack/react-query";
import { getHealth } from "@/api/health";
import { useAuthStore } from "@/stores/auth";

const { Title, Text } = Typography;

/** 首页占位:展示当前产品 + 服务健康状态。 */
export default function Dashboard() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isLoading, isError } = useQuery({
    queryKey: ["health"],
    queryFn: getHealth,
    refetchInterval: 10000,
  });

  return (
    <div>
      <Title level={4}>概览</Title>
      {!currentProductId && (
        <Alert
          type="info"
          showIcon
          message="请先在顶部选择产品"
          description="所有 per-product 数据(记忆/会话/策略等)按产品隔离,选择产品后即可访问。"
          style={{ marginBottom: 16 }}
        />
      )}
      <Card title="服务状态" loading={isLoading}>
        {isError ? (
          <Tag color="error">不可达</Tag>
        ) : (
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="当前产品">
              {currentProductId ?? "未选择"}
            </Descriptions.Item>
            <Descriptions.Item label="健康状态">
              {data ? <Tag color="success">{data.status}</Tag> : "-"}
            </Descriptions.Item>
            <Descriptions.Item label="服务 product_id">
              {data?.product_id ?? "-"}
            </Descriptions.Item>
          </Descriptions>
        )}
      </Card>
      <Card style={{ marginTop: 16 }} title="功能菜单">
        <Text type="secondary">
          左侧菜单为各功能模块入口,P0 阶段为占位框架,后续逐步填充业务页面。
        </Text>
      </Card>
    </div>
  );
}
