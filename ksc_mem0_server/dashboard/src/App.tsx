import { Navigate, Route, Routes } from "react-router-dom";
import { useAuthStore } from "@/stores/auth";
import MainLayout from "@/layouts/MainLayout";
import Login from "@/pages/Login";
import Dashboard from "@/pages/Dashboard";
import MemoryListPage from "@/pages/memories/MemoryListPage";
import MemorySearchPage from "@/pages/memories/MemorySearchPage";
import ProfileCrudPage from "@/pages/memories/ProfileCrudPage";
import DigestsPage from "@/pages/memories/DigestsPage";
import StrategiesPage from "@/pages/strategies/StrategiesPage";
import SessionsPage from "@/pages/sessions/SessionsPage";
import SummaryCrudPage from "@/pages/sessions/SummaryCrudPage";
import SharedSpacesPage from "@/pages/shared/SharedSpacesPage";
import SharedMemoriesPage from "@/pages/shared/SharedMemoriesPage";
import SharedSearchPage from "@/pages/shared/SharedSearchPage";
import SharedRulesPage from "@/pages/shared/SharedRulesPage";
import SensitiveRecordsPage from "@/pages/sensitive/SensitiveRecordsPage";
import SensitiveRulesPage from "@/pages/sensitive/SensitiveRulesPage";
import MonitorPage from "@/pages/monitor/MonitorPage";
import ProductsPage from "@/pages/settings/ProductsPage";
import ExtractionPage from "@/pages/settings/ExtractionPage";
import HealthPage from "@/pages/settings/HealthPage";
import ParamsPage from "@/pages/settings/ParamsPage";

export default function App() {
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated());

  return (
    <Routes>
      <Route path="/login" element={isAuthenticated ? <Navigate to="/" replace /> : <Login />} />
      {/* 未登录 → 登录页;已登录 → 主框架 + 子路由 */}
      <Route
        element={
          isAuthenticated ? <MainLayout /> : <Navigate to="/login" replace />
        }
      >
        <Route path="/" element={<Dashboard />} />
        {/* 记忆管理 */}
        <Route path="/page/memories/list" element={<MemoryListPage />} />
        <Route path="/page/memories/search" element={<MemorySearchPage />} />
        <Route path="/page/memories/profile" element={<ProfileCrudPage />} />
        <Route path="/page/memories/strategies" element={<StrategiesPage />} />
        <Route path="/page/memories/digests" element={<DigestsPage />} />
        {/* 会话管理 */}
        <Route path="/page/sessions" element={<SessionsPage />} />
        <Route path="/page/sessions/summary" element={<SummaryCrudPage />} />
        {/* 共享记忆 */}
        <Route path="/page/shared/spaces" element={<SharedSpacesPage />} />
        <Route path="/page/shared/memories" element={<SharedMemoriesPage />} />
        <Route path="/page/shared/search" element={<SharedSearchPage />} />
        <Route path="/page/shared/rules" element={<SharedRulesPage />} />
        {/* 安全管理 */}
        <Route path="/page/sensitive/records" element={<SensitiveRecordsPage />} />
        <Route path="/page/sensitive/rules" element={<SensitiveRulesPage />} />
        {/* 系统设置 */}
        <Route path="/page/settings/products" element={<ProductsPage />} />
        <Route path="/page/settings/extraction" element={<ExtractionPage />} />
        <Route path="/page/settings/health" element={<HealthPage />} />
        <Route path="/page/settings/monitor" element={<MonitorPage />} />
        <Route path="/page/settings/params" element={<ParamsPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
