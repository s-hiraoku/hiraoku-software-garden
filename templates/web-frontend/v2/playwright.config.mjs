import { defineConfig, devices } from "@playwright/test";

const PORT = 4173;

export default defineConfig({
  testDir: "./e2e",
  // Vitest や Jest が拾わない名前にする。
  testMatch: "**/*.e2e.{js,mjs,ts}",
  forbidOnly: true,
  use: {
    ...devices["Desktop Chrome"],
    baseURL: `http://localhost:${PORT}`,
    // 実行環境に入っている Chrome を使う。GitHub Actions の ubuntu-latest には最初から入っている。
    channel: "chrome",
    screenshot: "only-on-failure",
  },
  webServer: {
    // Vite と Next.js はこのまま動く。ほかの道具では起動コマンドを書き換える。
    command: `npm run dev -- --port ${PORT}`,
    url: `http://localhost:${PORT}`,
    // 動作中の別のサーバーを検査しないよう、必ず自分で起動する。
    reuseExistingServer: false,
  },
});
