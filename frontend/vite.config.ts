/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// En desarrollo (`npm run dev`) el proxy reenvía /api a la API local: el navegador ve un solo
// origen, igual que detrás de nginx en Docker. Así VITE_API_BASE_URL=/api/v1 sirve en los dos
// modos y no hace falta CORS (aunque la API lo tiene configurable con CORS_ORIGINS).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://localhost:8000", changeOrigin: true },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
  },
});
