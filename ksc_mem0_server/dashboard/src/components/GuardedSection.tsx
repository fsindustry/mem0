import { Alert, Empty, Spin } from "antd";
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";

interface Props<T> {
  queryKey: unknown[];
  queryFn: () => Promise<T>;
  /** 渲染数据 */
  children: (data: T) => ReactNode;
  /** 功能未开启时的兜底提示 */
  disabledMessage?: string;
  enabled?: boolean;
}

/** 包裹 useQuery,失败/未开启时渲染 Alert/Empty,不抛错(trace/sensitive 兜底)。 */
export default function GuardedSection<T>({
  queryKey,
  queryFn,
  children,
  disabledMessage = "该功能默认未开启",
  enabled = true,
}: Props<T>) {
  const { data, isFetching, isError, error } = useQuery({
    queryKey,
    queryFn,
    enabled,
    retry: false,
  });

  if (isFetching) return <Spin />;
  if (isError) {
    // 404/500 等(功能未开启)友好兜底
    const status = (error as { response?: { status?: number } })?.response?.status;
    const msg = status === 404 ? `${disabledMessage}(404)` : disabledMessage;
    return <Alert type="warning" showIcon message={msg} />;
  }
  if (!data || (Array.isArray(data) && data.length === 0)) {
    return <Empty />;
  }
  return <>{children(data)}</>;
}
