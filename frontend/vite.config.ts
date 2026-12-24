import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";

export default defineConfig({
  root: fileURLToPath(new URL(".", import.meta.url)),
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/auth": "http://127.0.0.1:8000",
      "/cores": "http://127.0.0.1:8000",
      "/dashboard": "http://127.0.0.1:8000",
      "/metrics": "http://127.0.0.1:8000",
      "/nodes": "http://127.0.0.1:8000",
      "/notifications": "http://127.0.0.1:8000",
      "/ops": "http://127.0.0.1:8000",
      "/proxy": "http://127.0.0.1:8000",
      "/scheduler": "http://127.0.0.1:8000",
      "/settings": "http://127.0.0.1:8000",
      "/task-center": "http://127.0.0.1:8000",
      "/viewer": {
        target: "http://127.0.0.1:8000",
        ws: true,
      },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
  },
});
