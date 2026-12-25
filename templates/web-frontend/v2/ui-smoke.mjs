// 画面テスト（Playwright）をガーデンのチェックとして動かす。対象固有の事情に合わせて書き換えてよい。
// 終了コード: 0 = 全テスト合格, 1 = 画面の挙動が不一致（UNSATISFIED）, 75 = 確かめられない（INCONCLUSIVE）
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { stripVTControlCharacters } from "node:util";

const evidenceDir = resolve(process.env.GARDEN_EVIDENCE_DIR ?? ".");
const reportPath = join(evidenceDir, "playwright-report.json");
const cli = join("node_modules", "@playwright", "test", "cli.js");

// 起動できないブラウザと使用中のポートは、画面の不具合ではなく環境の問題として扱う。
const TEST_ERRORS = [["browser_unavailable", /^(Error: )?browserType\.launch:/]];
// 次の二つは、テストの外で起きたエラーだけを見る。テスト自身のエラーは、同じ文面でも画面の不一致とする。
const RUNNER_ERRORS = [
  ...TEST_ERRORS,
  ["port_in_use", /^(Error: )?\S+ is already used, make sure that nothing is running/],
  ["no_tests", /^(Error: )?No tests found/],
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

// 失敗ごとに、環境の問題ならその理由を、それ以外なら undefined を返す。テスト名や出力は見ない。
function failureReasons({ errors = [], suites = [] }) {
  const tests = (suite) => [
    ...(suite.specs ?? []).flatMap((spec) => spec.tests),
    ...(suite.suites ?? []).flatMap(tests),
  ];
  const failed = suites.flatMap(tests).filter((test) => test.status === "unexpected");
  return [
    ...errors.map((error) => environmentReason(error, RUNNER_ERRORS)),
    ...failed.map((test) => environmentReason(test.results.at(-1)?.error, TEST_ERRORS)),
  ];
}

function environmentReason(error, known) {
  const message = stripVTControlCharacters(error?.message ?? "");
  return known.find(([, pattern]) => pattern.test(message))?.[0];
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

let report;
try {
  report = JSON.parse(readFileSync(reportPath, "utf8"));
} catch {
  // 観察結果がなければ、画面の不具合とは言えない。
  finish(75, "report_missing", { exit_code: run.status });
}
const { stats } = report;

const counts = {
  passed: stats.expected,
  failed: stats.unexpected,
  skipped: stats.skipped,
  flaky: stats.flaky,
};
if (run.status !== 0) {
  const reasons = failureReasons(report);
  // 一つでも環境以外の失敗があれば、画面の不一致として扱う。
  if (reasons.length > 0 && reasons.every(Boolean)) finish(75, reasons[0], { counts });
  finish(1, "ui_smoke_failed", { counts });
}
if (counts.passed + counts.flaky === 0) finish(75, "no_tests", { counts });
// まだ書いていないテスト（test.fixme / test.skip）が残る間は、合格にしない。
if (counts.skipped > 0) finish(75, "skipped_tests", { counts });
finish(0, "passed", { counts });
