import {
  AppstoreOutlined,
  MessageOutlined,
  SettingOutlined,
  ShareAltOutlined,
  BarChartOutlined,
  ProfileOutlined,
  LineChartOutlined,
} from "@ant-design/icons";
import { Layout, Menu, Button, theme } from "antd";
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

export default function MainLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const logout = useAuthStore((s) => s.logout);
  const { token } = theme.useToken();

  // 当前选中的菜单:取路径前缀匹配,首页 / 无高亮。
  const selectedKey = location.pathname === "/" ? "" : location.pathname;

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Sider breakpoint="lg" collapsedWidth="0">
        <div
          style={{
            height: 48,
            margin: 12,
            color: token.colorTextLightSolid,
            textAlign: "center",
            lineHeight: "48px",
            fontWeight: 600,
          }}
        >
          ksc-mem0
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
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            paddingInline: 16,
            background: token.colorBgContainer,
          }}
        >
          <ProductSwitcher />
          <Button
            onClick={() => {
              logout();
              navigate("/login");
            }}
          >
            退出登录
          </Button>
        </Header>
        <Content style={{ margin: 16 }}>
          <Outlet />
        </Content>
      </Layout>
    </Layout>
  );
}
