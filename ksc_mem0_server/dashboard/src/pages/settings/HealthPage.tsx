import { Descriptions, Tag } from "antd";
import { useQuery } from "@tanstack/react-query";
import PageContainer from "@/components/PageContainer";
import { getHealth } from "@/api/health";

export default function HealthPage() {
  const { data, isFetching } = useQuery({ queryKey: ["health"], queryFn: getHealth, refetchInterval: 10000 });
  if (isFetching) return <PageContainer title="健康状态"><span>加载中...</span></PageContainer>;
  return (
    <PageContainer title="健康状态">
      <Descriptions column={1} bordered size="small">
        <Descriptions.Item label="status">
          {data ? <Tag color="success">{data.status}</Tag> : "-"}
        </Descriptions.Item>
        <Descriptions.Item label="product_id">{data?.product_id ?? "-"}</Descriptions.Item>
      </Descriptions>
    </PageContainer>
  );
}
