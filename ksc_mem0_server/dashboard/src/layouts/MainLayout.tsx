import { useState } from "react";
import type { MenuProps } from "antd";
import {
  AppstoreOutlined,
  MessageOutlined,
  SettingOutlined,
  ShareAltOutlined,
  SafetyOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  LogoutOutlined,
} from "@ant-design/icons";
import { Layout, Menu, Button, theme, Breadcrumb, Tag, Space, Tooltip } from "antd";
import { Outlet, useLocation, useNavigate } from "react-router-dom";
import ProductSwitcher from "@/components/ProductSwitcher";
import { useAuthStore } from "@/stores/auth";

const { Header, Sider, Content } = Layout;

type MenuItem = Required<MenuProps>["items"][number];

// 5 分组菜单(每组含子项),路由统一 /page/* 前缀避开后端根级 API。
const menuItems: MenuItem[] = [
  {
    key: "memories",
    icon: <AppstoreOutlined />,
    label: "记忆管理",
    children: [
      { key: "/page/memories/list", label: "记忆列表" },
      { key: "/page/memories/search", label: "记忆检索" },
      { key: "/page/memories/profile", label: "用户画像" },
      { key: "/page/memories/strategies", label: "提取策略" },
      { key: "/page/memories/digests", label: "摘要盒 Digests" },
    ],
  },
  {
    key: "sessions",
    icon: <MessageOutlined />,
    label: "会话管理",
    children: [
      { key: "/page/sessions", label: "会话列表" },
      { key: "/page/sessions/summary", label: "会话摘要" },
    ],
  },
  {
    key: "shared",
    icon: <ShareAltOutlined />,
    label: "共享记忆",
    children: [
      { key: "/page/shared/spaces", label: "共享空间管理" },
      { key: "/page/shared/memories", label: "共享记忆列表" },
      { key: "/page/shared/search", label: "共享记忆检索" },
      { key: "/page/shared/rules", label: "共享规则管理" },
    ],
  },
  {
    key: "sensitive",
    icon: <SafetyOutlined />,
    label: "安全管理",
    children: [
      { key: "/page/sensitive/records", label: "敏感词过滤记录" },
      { key: "/page/sensitive/rules", label: "敏感词规则设置" },
    ],
  },
  {
    key: "settings",
    icon: <SettingOutlined />,
    label: "系统设置",
    children: [
      { key: "/page/settings/products", label: "产品管理" },
      { key: "/page/settings/extraction", label: "抽取补偿" },
      { key: "/page/settings/health", label: "健康状态" },
      { key: "/page/settings/monitor", label: "用量监控" },
      { key: "/page/settings/params", label: "参数组" },
    ],
  },
];

// 路径 → 面包屑 label 映射(展平所有子项)
const labelMap: Record<string, string> = {};
const groupLabel: Record<string, string> = {};
menuItems.forEach((g) => {
  if (g && "children" in g && g.children && "label" in g) {
    groupLabel[g.key as string] = g.label as string;
    g.children.forEach((c) => {
      if (c && "key" in c && "label" in c) labelMap[c.key as string] = c.label as string;
    });
  }
});

// 路径 → 所属分组 key
function groupOf(pathname: string): string {
  for (const g of menuItems) {
    if (g && "children" in g && g.children && "key" in g) {
      if (g.children.some((c) => c && "key" in c && c.key === pathname)) {
        return g.key as string;
      }
    }
  }
  return "";
}

export default function MainLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const logout = useAuthStore((s) => s.logout);
  const currentProductId = useAuthStore((s) => s.currentProductId);
  const { token } = theme.useToken();

  const [collapsed, setCollapsed] = useState(false);
  // openKeys 受控:初始展开当前路由所属分组,用户可自由展开/折叠多个分组。
  // 不能写死成"仅当前分组",否则点击其它分组的子菜单时 openKeys 被压回旧分组,跳转失效。
  const [openKeys, setOpenKeys] = useState<string[]>(
    groupOf(location.pathname) ? [groupOf(location.pathname)] : ["memories"],
  );

  const isHome = location.pathname === "/";
  const selectedKey = isHome ? "" : location.pathname;
  const openGroup = groupOf(location.pathname);

  // 面包屑:首页"概览",子页"分组 / 子项"
  const subLabel = isHome ? "" : labelMap[location.pathname] ?? "";
  const gLabel = isHome ? "" : groupLabel[openGroup] ?? "";

  // 切换分组展开/折叠(SubMenu 标题点击);同组折叠再展开。
  const onOpenChange = (keys: string[]) => {
    setOpenKeys(keys);
  };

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
          openKeys={collapsed ? [] : openKeys}
          onOpenChange={onOpenChange}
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
            items={
              isHome
                ? [{ title: "ksc-mem0" }, { title: "概览" }]
                : [
                    { title: "ksc-mem0" },
                    { title: gLabel },
                    { title: subLabel },
                  ]
            }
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
