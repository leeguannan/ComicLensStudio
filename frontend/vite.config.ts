import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// 开发服务器把 /api 代理到本地 FastAPI 审核台（comiclens serve，默认 127.0.0.1:8123）。
// 可通过 VITE_API_ORIGIN 覆盖后端地址。
const apiOrigin = process.env.VITE_API_ORIGIN || "http://127.0.0.1:8123";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: apiOrigin,
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
});
