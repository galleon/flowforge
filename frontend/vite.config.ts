/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In dev, /api is proxied to the backend (override with FLOWFORGE_API=http://host:port).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": { target: process.env.FLOWFORGE_API ?? "http://localhost:8000", changeOrigin: true } },
  },
  test: { environment: "node" },
});
