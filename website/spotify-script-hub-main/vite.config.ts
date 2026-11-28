import { defineConfig } from "vite";
import react from "@vitejs/plugin-react-swc";
import path from "path";
import { loadEnv } from "vite";

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const base = mode === "production" ? env.VITE_BASE_PATH || "/" : "/";

  return {
    base,
    define: {
      // Short commit of the deployed build (GitHub Actions sets GITHUB_SHA); "local" otherwise.
      __APP_BUILD__: JSON.stringify((process.env.GITHUB_SHA || "local").slice(0, 7)),
    },
    server: {
      host: "::",
      port: 8080,
      hmr: {
        overlay: false,
      },
    },
    plugins: [react()],
    resolve: {
      alias: {
        "@": path.resolve(__dirname, "./src"),
      },
    },
  };
});
