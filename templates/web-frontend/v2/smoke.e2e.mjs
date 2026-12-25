import { expect, test } from "@playwright/test";

// INV-001 は主要な操作のすべてに及ぶため、どのテストでも、終わりにエラーがないことを確かめる。
let errors;

test.beforeEach(({ page }) => {
  errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
});

test.afterEach(() => {
  expect(errors, "INV-001: 未処理のエラーが出ない").toEqual([]);
});

test("INV-001: 画面を開いても、未処理のエラーが出ない", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toContainText(/\S/);
});

// 対象の主要な操作に書き換え、test.fixme を test に変える。残っている間、判定は INCONCLUSIVE になる。
test.fixme("AC-001: 操作して保存した内容が、ページを開き直しても表示される", async ({ page }) => {
  await page.goto("/");
});
