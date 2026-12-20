import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { pageInputs, STAMP } from "./page-stamp";

// The hub serves the build at /app/ (ui/dist/index.html with the token injected) and /app/assets/*.
export default defineConfig({
  base: "/app/",
  plugins: [
    react(),
    {
      name: "fleet-page-stamp",
      apply: "build",
      generateBundle() {
        this.emitFile({ type: "asset", fileName: STAMP, source: pageInputs(import.meta.dirname) + "\n" });
      },
    },
  ],
  build: { outDir: "dist", assetsDir: "assets", emptyOutDir: true },
  // mock.ts imports the contract fixtures from test/fixtures/ui/api/, outside ui/.
  server: { fs: { allow: [".."] } },
});
