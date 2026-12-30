import { create } from "zustand";
import { persist } from "zustand/middleware";

interface AuthState {
  apiKey: string;
  currentProductId: string | null;
  setApiKey: (key: string) => void;
  setCurrentProductId: (productId: string) => void;
  logout: () => void;
  isAuthenticated: () => boolean;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      // AUTH_DISABLED 模式下用占位值供拦截器注入,后端忽略。
      apiKey: "",
      currentProductId: null,
      setApiKey: (key) => set({ apiKey: key }),
      setCurrentProductId: (productId) => set({ currentProductId: productId }),
      logout: () => set({ apiKey: "", currentProductId: null }),
      // 登录态由 apiKey 非空判定;AUTH_DISABLED 模式下登录时也会写入占位 key。
      isAuthenticated: () => get().apiKey !== "",
    }),
    { name: "ksc-mem0-auth" },
  ),
);
