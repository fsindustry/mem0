import { useState } from "react";
import { Table } from "antd";
import type { ColumnsType } from "antd/es/table";
import type { TableProps } from "antd";
import { useQuery } from "@tanstack/react-query";
import { useAuthStore } from "@/stores/auth";

interface Paged<T> {
  results: T[];
  count?: number;
  total?: number;
  next?: string | null;
  previous?: string | null;
}

interface ResourceTableProps<T> {
  queryKey: unknown[];
  queryFn: (params: { page: number; pageSize: number }) => Promise<Paged<T>>;
  columns: ColumnsType<T>;
  rowKey: (record: T) => string;
  pageSize?: number;
  extraParams?: Record<string, unknown>;
  /** 行选择(批量操作) */
  rowSelection?: TableProps<T>["rowSelection"];
}

/** antd Table + TanStack Query 服务端分页封装。
 * query key 首位含 currentProductId,产品切换自动重查。 */
export default function ResourceTable<T extends object>({
  queryKey,
  queryFn,
  columns,
  rowKey,
  pageSize: defaultPageSize = 10,
  extraParams,
  rowSelection,
}: ResourceTableProps<T>) {
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(defaultPageSize);

  const { data, isFetching } = useQuery({
    queryKey: [currentProductId, ...queryKey, page, pageSize, extraParams],
    queryFn: () => queryFn({ page, pageSize }),
    enabled: !!currentProductId,
    placeholderData: (prev) => prev,
  });

  const total = data?.count ?? data?.total ?? data?.results.length ?? 0;

  return (
    <Table<T>
      rowKey={rowKey}
      columns={columns}
      dataSource={data?.results ?? []}
      loading={isFetching}
      rowSelection={rowSelection}
      pagination={{
        current: page,
        pageSize,
        total,
        showSizeChanger: true,
        showTotal: (t) => `共 ${t} 条`,
        onChange: (p, ps) => {
          setPage(p);
          setPageSize(ps);
        },
      }}
      scroll={{ x: "max-content" }}
    />
  );
}
