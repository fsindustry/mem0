import { useState } from "react";
import {
  AppstoreOutlined,
  MessageOutlined,
  SettingOutlined,
  ShareAltOutlined,
  BarChartOutlined,
  ProfileOutlined,
  LineChartOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  LogoutOutlined,
} from "@ant-design/icons";
import { Layout, Menu, Button, theme, Breadcrumb, Tag, Space, Tooltip } from "antd";
import { Outlet, useLocation, useNavigate } from "react-router-dom";
import ProductSwitcher from "@/components/ProductSwitcher";
import { useAuthStore } from "@/stores/auth";

const { Header, Sider, Content } = Layout;

// 7 个一级菜单(P0 占位),路由统一 /page/* 前缀避开后端根级 API。
const menuItems = [
  { key: "/page/memories", icon: <AppstoreOutlined />, label: "记忆管理" },
  { key: "/page/sessions", icon: <MessageOutlined />, label: "会话回溯" },
  { key: "/page/strategies", icon: <SettingOutlined />, label: "策略配置" },
  { key: "/page/profile", icon: <ProfileOutlined />, label: "画像与摘要" },
  { key: "/page/shared", icon: <ShareAltOutlined />, label: "共享空间" },
  { key: "/page/monitor", icon: <BarChartOutlined />, label: "用量监控" },
  { key: "/page/settings", icon: <LineChartOutlined />, label: "系统设置" },
];

// 路径 → 面包屑 label 映射
const labelMap: Record<string, string> = Object.fromEntries(
  menuItems.map((m) => [m.key, m.label]),
);

export default function MainLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const logout = useAuthStore((s) => s.logout);
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { token } = theme.useToken();

  const [collapsed, setCollapsed] = useState(false);

  // 当前选中的菜单:取路径前缀匹配,首页 / 无高亮。
  const selectedKey = location.pathname === "/" ? "" : location.pathname;

  // 面包屑:首页显示"概览",子页显示对应菜单名
  const isHome = location.pathname === "/";
  const breadcrumbLabel = isHome ? "概览" : labelMap[location.pathname] ?? "";

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Sider
        collapsible
        collapsed={collapsed}
        onCollapse={setCollapsed}
        breakpoint="lg"
        collapsedWidth="0"
        trigger={null}
        style={{ overflow: "auto", height: "100vh", position: "sticky", top: 0, left: 0 }}
      >
        <div
          style={{
            height: 48,
            margin: 12,
            color: token.colorTextLightSolid,
            textAlign: "center",
            lineHeight: "48px",
            fontWeight: 600,
            whiteSpace: "nowrap",
            overflow: "hidden",
          }}
        >
          {collapsed ? "k" : "ksc-mem0"}
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={selectedKey ? [selectedKey] : []}
          items={menuItems}
          onClick={({ key }) => navigate(key)}
        />
      </Sider>
      <Layout>
        <Header
          style={{
            position: "sticky",
            top: 0,
            zIndex: 10,
            display: "flex",
            alignItems: "center",
            gap: 16,
            paddingInline: 16,
            background: token.colorBgContainer,
            borderBottom: `1px solid ${token.colorBorderSecondary}`,
          }}
        >
          <Button
            type="text"
            icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            onClick={() => setCollapsed(!collapsed)}
            style={{ fontSize: 16, width: 40, height: 40 }}
          />
          <Breadcrumb
            items={[{ title: "ksc-mem0" }, { title: breadcrumbLabel || "概览" }]}
            style={{ flex: 1 }}
          />
          <Space size={12}>
            <ProductSwitcher />
            {currentProductId && (
              <Tooltip title="当前产品">
                <Tag color="blue" style={{ margin: 0 }}>
                  {currentProductId}
                </Tag>
              </Tooltip>
            )}
            <Button
              type="text"
              icon={<LogoutOutlined />}
              onClick={() => {
                logout();
                navigate("/login");
              }}
            >
              退出
            </Button>
          </Space>
        </Header>
        <Content className="app-content">
          <Outlet />
        </Content>
      </Layout>
    </Layout>
  );
}
