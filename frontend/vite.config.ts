import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// The console calls the API on the same origin; in development Vite forwards /api and
// /health to the FastAPI server (python -m app.api.server, 127.0.0.1:8000).
const api = process.env.MARICO_API_URL || "http://127.0.0.1:8000"; // empty = default

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: { "/api": api, "/health": api },
  },
  preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy: { "/api": api, "/health": api } },
  test: { environment: "node" },
});
