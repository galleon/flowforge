/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In dev, /api is proxied to the backend (override with FLOWFORGE_API=http://host:port).
const API = process.env.FLOWFORGE_API ?? "http://localhost:8000";
// The MCP sign-in keeps the dev server's own address (Host), so its links lead back here.
const SAME_HOST = { target: API, changeOrigin: false };

export default defineConfig({
  plugins: [react()],
  define: { "import.meta.env.VITE_VERSION": JSON.stringify(process.env.npm_package_version ?? "dev") },
  server: {
    port: 5173,
    proxy: {
      "/api/mcp": SAME_HOST,
      "/oauth/": SAME_HOST,
      "^/\\.well-known/oauth-": SAME_HOST,
      "/api": { target: API, changeOrigin: true },
    },
  },
  test: { environment: "node" },
});
