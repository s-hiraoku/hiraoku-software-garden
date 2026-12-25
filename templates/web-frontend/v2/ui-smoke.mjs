// 画面テスト（Playwright）をガーデンのチェックとして動かす。対象固有の事情に合わせて書き換えてよい。
// 終了コード: 0 = 全テスト合格, 1 = 画面の挙動が不一致（UNSATISFIED）, 75 = 確かめられない（INCONCLUSIVE）
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";

const evidenceDir = resolve(process.env.GARDEN_EVIDENCE_DIR ?? ".");
const reportPath = join(evidenceDir, "playwright-report.json");
const cli = join("node_modules", "@playwright", "test", "cli.js");

// 起動できないブラウザと使用中のポートは、画面の不具合ではなく環境の問題として扱う。
const ENVIRONMENT_ERRORS = [
  ["browser_unavailable", /Executable doesn't exist|distribution '[^']+' is not found|browserType\.launch:/],
  ["port_in_use", /is already used, make sure that nothing is running/],
];

function finish(code, reason, extra = {}) {
  const result = { passed: code === 0, reason, ...extra };
  writeFileSync(join(evidenceDir, "ui-smoke-result.json"), JSON.stringify(result, null, 2) + "\n");
  console.log(`ui smoke: ${reason}`);
  process.exit(code);
}

// ガーデンは毎回新しい作業用ワークツリーで動くため、依存がなければここで復元する。
function installDependencies() {
  const installers = [
    ["package-lock.json", "npm", ["ci", "--no-audit", "--no-fund"]],
    ["pnpm-lock.yaml", "pnpm", ["install", "--frozen-lockfile"]],
  ];
  const found = installers.find(([lockfile]) => existsSync(lockfile));
  if (!found) finish(75, "lockfile_not_supported");
  const [, command, args] = found;
  if (spawnSync(command, args, { stdio: "inherit" }).status !== 0) finish(75, "install_failed");
}

if (!existsSync("node_modules")) installDependencies();
if (!existsSync(cli)) {
  console.error("@playwright/test がありません。`npm install --save-dev @playwright/test` で追加してください。");
  finish(75, "playwright_not_installed");
}

const run = spawnSync(
  process.execPath,
  [cli, "test", "--reporter=list,json", `--output=${join(evidenceDir, "test-results")}`],
  { stdio: "inherit", env: { ...process.env, PLAYWRIGHT_JSON_OUTPUT_NAME: reportPath } },
);

let raw = "";
let stats;
try {
  raw = readFileSync(reportPath, "utf8");
  stats = JSON.parse(raw).stats;
} catch {
  finish(run.status === 0 ? 75 : 1, "report_missing", { exit_code: run.status });
}

const counts = {
  passed: stats.expected,
  failed: stats.unexpected,
  skipped: stats.skipped,
  flaky: stats.flaky,
};
if (run.status !== 0) {
  const environment = ENVIRONMENT_ERRORS.find(([, pattern]) => pattern.test(raw));
  if (environment) finish(75, environment[0], { counts });
  if (/No tests found/.test(raw)) finish(75, "no_tests", { counts });
  finish(1, "ui_smoke_failed", { counts });
}
if (counts.passed + counts.flaky === 0) finish(75, "no_tests", { counts });
// まだ書いていないテスト（test.fixme / test.skip）が残る間は、合格にしない。
if (counts.skipped > 0) finish(75, "skipped_tests", { counts });
finish(0, "passed", { counts });
