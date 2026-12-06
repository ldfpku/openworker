import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// Standalone test config (kept separate from vite.config.ts so the production `vite build` is
// untouched). Reused by later frontend phases — add new `*.test.tsx` files under src/.
export default defineConfig({
  plugins: [react()],
  // vite.config.ts injects this from tauri.conf.json; tests get a fixed stand-in so the
  // version row renders deterministically instead of depending on the current release number.
  define: {
    __APP_VERSION__: JSON.stringify("9.9.9"),
    __RELEASE_NOTES__: JSON.stringify({
      "9.9.9": "新增更新前后版本说明查阅弹窗。\n\n【新增与改进】\n\n- 版本说明 · 支持在升级前后随时查看更新重点。",
      "9.9.8": "历史版本稳定性优化。\n\n【修复】\n\n- 会话标题 · 清理自动生成标题中的多余标记。",
    }),
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    // Mirrors main.tsx's pre-render initI18n() so components under test resolve through the
    // real catalog config (both key styles, separators off) — not a second, English-only init.
    setupFiles: ["src/setupTests.ts"],
  },
});
