import { defineConfig } from "vitest/config";

// FTF-H029-P0-F1: the real production build. These specs run `next build` + `next start` and drive
// the served app in real Chromium, so they are NOT in the default vitest include (vitest.config.ts);
// CI runs them in their own job (`web-live-build-integration`).
export default defineConfig({
  oxc: { jsx: { runtime: "automatic" } },
  test: {
    include: ["apps/web/tests/live_build/**/*.livebuild.ts"],
    passWithNoTests: false,
    testTimeout: 120_000,
    hookTimeout: 300_000,
    fileParallelism: false,
  },
});
