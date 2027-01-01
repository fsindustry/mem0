import {
  Card,
  Descriptions,
  Alert,
  Typography,
  Tag,
  Statistic,
  Table,
  Row,
  Col,
} from "antd";
import {
  DatabaseOutlined,
  TeamOutlined,
  AppstoreOutlined,
  HeartOutlined,
} from "@ant-design/icons";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import { getHealth } from "@/api/health";
import { getStats, type StatsUser } from "@/api/stats";
import { useAuthStore } from "@/stores/auth";

const { Title } = Typography;

const userColumns: ColumnsType<StatsUser> = [
  { title: "user_id", dataIndex: "user_id", width: 200 },
  { title: "记忆总数", dataIndex: "memory_count", width: 100 },
  { title: "fact", dataIndex: "fact_memory_count", width: 80 },
  { title: "profile", dataIndex: "profile_memory_count", width: 90 },
  { title: "summary", dataIndex: "summary_memory_count", width: 90 },
  { title: "首次记忆", dataIndex: "first_memory_at", width: 180 },
  { title: "最近记忆", dataIndex: "last_memory_at", width: 180 },
];

/** 首页:服务健康 + 统计概览。 */
export default function Dashboard() {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isLoading, isError } = useQuery({
    queryKey: ["health"],
    queryFn: getHealth,
    refetchInterval: 10000,
  });
  const { data: stats, isFetching: statsLoading } = useQuery({
    queryKey: [currentProductId, "stats"],
    queryFn: getStats,
    enabled: !!currentProductId,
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

      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} sm={12} lg={6}>
          <Card className="card-wrap">
            <Statistic
              title="记忆总数"
              value={stats?.total_memories ?? "-"}
              loading={statsLoading}
              prefix={<DatabaseOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="card-wrap">
            <Statistic
              title="用户总数"
              value={stats?.total_users ?? "-"}
              loading={statsLoading}
              prefix={<TeamOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="card-wrap">
            <Statistic
              title="当前产品"
              value={currentProductId ?? "未选择"}
              loading={isLoading}
              prefix={<AppstoreOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="card-wrap">
            <Statistic
              title="健康状态"
              value={data?.status ?? (isError ? "不可达" : "-")}
              prefix={<HeartOutlined />}
              valueStyle={{ color: isError ? "#cf1322" : "#3f8600" }}
            />
          </Card>
        </Col>
      </Row>

      <Card
        className="card-wrap"
        title="服务状态"
        loading={isLoading}
        style={{ marginBottom: 16 }}
      >
        {isError ? (
          <Tag color="error">不可达</Tag>
        ) : (
          <Descriptions column={2} bordered size="small">
            <Descriptions.Item label="当前产品">
              {currentProductId ?? "未选择"}
            </Descriptions.Item>
            <Descriptions.Item label="健康状态">
              {data ? <Tag color="success">{data.status}</Tag> : "-"}
            </Descriptions.Item>
            <Descriptions.Item label="服务 product_id">
              {data?.product_id ?? "-"}
            </Descriptions.Item>
            <Descriptions.Item label="统计生成时间">
              {stats?.generated_at ?? "-"}
            </Descriptions.Item>
          </Descriptions>
        )}
      </Card>

      {currentProductId && (
        <Card className="card-wrap" title="用户记忆统计">
          <Table<StatsUser>
            rowKey="user_id"
            columns={userColumns}
            dataSource={stats?.users ?? []}
            loading={statsLoading}
            pagination={{ pageSize: 10, showSizeChanger: true }}
            scroll={{ x: "max-content" }}
          />
        </Card>
      )}
    </div>
  );
}
