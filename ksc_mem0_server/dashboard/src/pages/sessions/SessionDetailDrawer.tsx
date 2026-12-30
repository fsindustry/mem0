import { Drawer, Tabs, List, Tag, Table, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useQuery } from "@tanstack/react-query";
import {
  getSessionMessages,
  getSessionMemories,
  type SessionMemory,
  type SessionMemoryFact,
} from "@/api/sessions";
import { useAuthStore } from "@/stores/auth";

const { Text } = Typography;

interface Props {
  dataId: string | null;
  onClose: () => void;
}

export default function SessionDetailDrawer({ dataId, onClose }: Props) {
  const currentProductId = useAuthStore((s) => s.currentProductId);

  return (
    <Drawer
      title={`会话详情 ${dataId ?? ""}`}
      open={!!dataId}
      onClose={onClose}
      width={720}
    >
      {dataId && (
        <Tabs
          items={[
            {
              key: "messages",
              label: "原始消息",
              children: <MessagesTab dataId={dataId} />,
            },
            {
              key: "memories",
              label: "关联记忆",
              children: <MemoriesTab dataId={dataId} />,
            },
          ]}
        />
      )}
    </Drawer>
  );

  function MessagesTab({ dataId }: { dataId: string }) {
    const { data, isFetching } = useQuery({
      queryKey: [currentProductId, "session-messages", dataId],
      queryFn: () => getSessionMessages(dataId, { page: 1, page_size: 200 }),
    });
    return (
      <List
        loading={isFetching}
        dataSource={data?.results ?? []}
        locale={{ emptyText: "无消息" }}
        renderItem={(item, idx) => (
          <List.Item>
            <List.Item.Meta
              avatar={<Tag color={item.role === "user" ? "blue" : "green"}>{item.role ?? "?"}</Tag>}
              title={<Text type="secondary">#{idx + 1}</Text>}
              description={
                <span style={{ whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
                  {item.content ?? ""}
                </span>
              }
            />
          </List.Item>
        )}
      />
    );
  }
}

const factColumns: ColumnsType<SessionMemoryFact> = [
  { title: "id", dataIndex: "id", width: 200, ellipsis: true },
  { title: "memory", dataIndex: "memory", ellipsis: true },
  { title: "type", dataIndex: "memory_type", width: 100 },
];

function MemoriesTab({ dataId }: { dataId: string }) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, "session-memories", dataId],
    queryFn: () => getSessionMemories(dataId, { page: 1, page_size: 100 }),
  });

  const columns: ColumnsType<SessionMemory> = [
    { title: "id", dataIndex: "id", width: 200, ellipsis: true },
    { title: "memory", dataIndex: "memory", ellipsis: true },
    { title: "type", dataIndex: "memory_type", width: 100 },
    { title: "created_at", dataIndex: "created_at", width: 180 },
  ];

  return (
    <Table<SessionMemory>
      rowKey="id"
      columns={columns}
      dataSource={data?.results ?? []}
      loading={isFetching}
      pagination={false}
      expandable={{
        rowExpandable: (r) => !!r.facts?.length,
        expandedRowRender: (r) => (
          <Table<SessionMemoryFact>
            rowKey="id"
            columns={factColumns}
            dataSource={r.facts ?? []}
            pagination={false}
            size="small"
          />
        ),
      }}
      scroll={{ x: "max-content" }}
    />
  );
}
