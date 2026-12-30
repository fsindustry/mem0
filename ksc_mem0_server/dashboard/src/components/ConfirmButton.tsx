import { Button, Popconfirm } from "antd";
import type { ButtonProps } from "antd";

interface ConfirmButtonProps {
  onConfirm: () => void;
  title?: string;
  children: React.ReactNode;
  danger?: boolean;
  type?: ButtonProps["type"];
  size?: ButtonProps["size"];
  loading?: boolean;
}

/** Popconfirm + Button,删除/启停等危险操作。 */
export default function ConfirmButton({
  onConfirm,
  title = "确认执行此操作?",
  children,
  danger,
  type = "link",
  size = "small",
  loading,
}: ConfirmButtonProps) {
  return (
    <Popconfirm title={title} onConfirm={onConfirm} okText="确认" cancelText="取消">
      <Button type={type} danger={danger} size={size} loading={loading}>
        {children}
      </Button>
    </Popconfirm>
  );
}
