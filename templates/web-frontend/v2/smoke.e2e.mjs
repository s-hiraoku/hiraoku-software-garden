import { expect, test } from "@playwright/test";

test("INV-001: 画面を開いても、未処理のエラーが出ない", async ({ page }) => {
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  await page.goto("/");
  await expect(page.locator("body")).toContainText(/\S/);
  expect(errors).toEqual([]);
});

// 対象の主要な操作に書き換え、test.fixme を test に変える。残っている間、判定は INCONCLUSIVE になる。
test.fixme("AC-001: 操作して保存した内容が、ページを開き直しても表示される", async ({ page }) => {
  await page.goto("/");
});
