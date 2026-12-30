import { Navigate, Route, Routes } from "react-router-dom";
import { useAuthStore } from "@/stores/auth";
import MainLayout from "@/layouts/MainLayout";
import Login from "@/pages/Login";
import Dashboard from "@/pages/Dashboard";
import MemoriesPage from "@/pages/memories/MemoriesPage";
import SessionsPage from "@/pages/sessions/SessionsPage";
import StrategiesPage from "@/pages/strategies/StrategiesPage";
import SettingsPage from "@/pages/settings/SettingsPage";
import MonitorPage from "@/pages/monitor/MonitorPage";
import ProfilePage from "@/pages/profile/ProfilePage";
import SharedPage from "@/pages/shared/SharedPage";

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
        <Route path="/page/memories" element={<MemoriesPage />} />
        <Route path="/page/sessions" element={<SessionsPage />} />
        <Route path="/page/strategies" element={<StrategiesPage />} />
        <Route path="/page/profile" element={<ProfilePage />} />
        <Route path="/page/shared" element={<SharedPage />} />
        <Route path="/page/monitor" element={<MonitorPage />} />
        <Route path="/page/settings" element={<SettingsPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
