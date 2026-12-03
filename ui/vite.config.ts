import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  server: {
    // The api serves HTTPS with a dev-CA cert: run with NODE_EXTRA_CA_CERTS=ca.crt,
    // and add this dev server's origin to the api's UI_ORIGIN.
    proxy: { "/api": { target: "https://api:8000", ws: true } },
  },
  build: { sourcemap: false, assetsInlineLimit: 0, chunkSizeWarningLimit: 700 },
  test: { environment: "jsdom", testTimeout: 20_000, setupFiles: "./test/setup.ts", css: { modules: { classNameStrategy: "non-scoped" } } },
});
