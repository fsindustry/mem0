import { useState } from "react";
import { Card, Form, Input, Button, Typography, Alert, App } from "antd";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { getProducts } from "@/api/products";
import { useAuthStore } from "@/stores/auth";

const { Title, Text } = Typography;

/** 登录页:输入 API Key(或留空,AUTH_DISABLED 模式),调 /v1/products 验证。 */
export default function Login() {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const setApiKey = useAuthStore((s) => s.setApiKey);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { message } = App.useApp();

  const onFinish = async (values: { apiKey: string }) => {
    setLoading(true);
    setError(null);
    // 先写入 store,使 axios 拦截器带上 Key 验证。
    setApiKey(values.apiKey || "dev-no-key");
    try {
      await getProducts();
      message.success("登录成功");
      queryClient.invalidateQueries({ queryKey: ["products"] });
      navigate("/");
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status === 401) {
        setError("API Key 无效或已吊销");
      } else {
        setError("无法连接服务,请确认后端已启动");
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background:
          "radial-gradient(circle at 30% 20%, #1a2a3a 0%, #0f1419 60%)",
      }}
    >
      <Card
        className="card-wrap"
        style={{ width: 400, boxShadow: "0 8px 24px rgba(0,0,0,0.45)" }}
      >
        <Title level={3} style={{ textAlign: "center", marginBottom: 24 }}>
          ksc-mem0 管理界面
        </Title>
        <Form layout="vertical" onFinish={onFinish} initialValues={{ apiKey: "" }}>
          <Form.Item
            label="API Key"
            name="apiKey"
            extra={<Text type="secondary">AUTH_DISABLED 模式可留空</Text>}
          >
            <Input.Password placeholder="输入 API Key 或 ADMIN_API_KEY" autoComplete="off" />
          </Form.Item>
          {error && (
            <Alert type="error" message={error} showIcon style={{ marginBottom: 16 }} />
          )}
          <Form.Item>
            <Button type="primary" htmlType="submit" loading={loading} block>
              登录
            </Button>
          </Form.Item>
        </Form>
      </Card>
    </div>
  );
}
