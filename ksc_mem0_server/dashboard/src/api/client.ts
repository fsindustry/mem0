import axios from "axios";
import { useAuthStore } from "@/stores/auth";

// axios 实例:请求拦截注入 X-API-Key + X-Product-Id;响应拦截 401 清登录态跳 /login。
const client = axios.create({
  // 开发期 Vite proxy 代理 /v1 /health 等到后端;生产同源。
  baseURL: "",
  timeout: 30000,
});

client.interceptors.request.use((config) => {
  const { apiKey, currentProductId } = useAuthStore.getState();
  if (apiKey) {
    config.headers["X-API-Key"] = apiKey;
  }
  if (currentProductId) {
    config.headers["X-Product-Id"] = currentProductId;
  }
  return config;
});

client.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (error?.response?.status === 401) {
      // Key 失效:清登录态,跳登录页(避免在非浏览器环境崩)。
      useAuthStore.getState().logout();
      if (typeof window !== "undefined" && window.location.pathname !== "/login") {
        window.location.href = "/login";
      }
    }
    return Promise.reject(error);
  },
);

export default client;
