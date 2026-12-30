import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath, URL } from "node:url";

// 后端默认 8000;开发期 Vite dev server 5173 代理 API 到后端。
const API_TARGET = process.env.VITE_API_TARGET || "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/v1": { target: API_TARGET, changeOrigin: true },
      "/health": { target: API_TARGET, changeOrigin: true },
      "/ready": { target: API_TARGET, changeOrigin: true },
      "/memories": { target: API_TARGET, changeOrigin: true },
      "/search": { target: API_TARGET, changeOrigin: true },
    },
  },
  build: {
    // 产物输出到 ksc_mem0_server/static/,由 FastAPI catch-all 托管。
    outDir: "../static",
    emptyOutDir: true,
  },
});
