import { test, expect } from "@playwright/test";

test("only the published domain persists progress across tabs", async ({
  context, request, baseURL,
}) => {
  const host = "game.example.org";
  const origin = "https://" + host;
  const manage = async (action: string, values: Record<string, unknown>) => {
    const res = await request.post("/api/sites", {
      headers: { Authorization: "Bearer offline-console-test", Origin: baseURL! },
      data: { action, group_id: "90009", ...values },
    });
    expect(res.ok(), await res.text()).toBeTruthy();
    return res.json();
  };
  const saved = await manage("save", { revision: 0, enabled: true, policy: "auto", host });
  const edits = [{ path: "index.html", content: `<p id="progress"></p><script>
    const output = document.querySelector("#progress");
    try {
      output.textContent = localStorage.getItem("level") || "1";
      localStorage.setItem("level", "2");
    } catch (error) { output.textContent = error.name; }
  </script>` }];
  const first = await manage("edit", { revision: saved.revision, edits });
  const live = await manage("publish", { revision: first.revision, number: first.draft });
  const draft = await manage("edit", {
    revision: live.revision,
    edits: [{ path: "index.html", find: "<script>", replace: "<h1>Draft</h1><script>" }],
  });
  // Preserve the real CSP from the local HTTP server under a synthetic HTTPS origin.
  await context.route(origin + "/**", async (route) => {
    const response = await request.get(new URL(route.request().url()).pathname, {
      headers: { Host: host, "Accept-Encoding": "identity" },
    });
    await route.fulfill({ response });
  });
  for (const [path, value] of [["/", "1"], [draft.preview_path, "SecurityError"], ["/", "2"]]) {
    const tab = await context.newPage();
    await tab.goto(origin + path);
    await expect(tab.locator("#progress")).toHaveText(value);
    await tab.close();
  }
});

for (const javaScriptEnabled of [true, false]) {
  test(`mobile opens static pages directly, JS ${javaScriptEnabled}`, async ({ browser, baseURL }) => {
    const page = await browser.newPage({
      baseURL, javaScriptEnabled, viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true,
    });
    const response = await page.goto(`/s/${"f".repeat(40)}/`);
    expect(response?.status()).toBe(200);
    const body = await response!.body();
    expect(body.length).toBeGreaterThan(2_600_000);
    expect(body.toString()).toContain("<h1>月下读漫</h1>");
    await expect(page.locator("h1")).toBeVisible();
    await expect(page.locator("iframe, #opening")).toHaveCount(0);
    await expect(page.locator("img")).toHaveJSProperty("naturalWidth", 1400);
    expect(await page.evaluate(() => window.origin)).toBe("null");
    await page.getByText("介绍").click();
    await expect(page.getByText("回首页")).toBeVisible();
    await expect(page).toHaveURL(/\?page=about\.html$/);
    await page.getByText("回首页").click();
    await expect(page.locator("img")).toHaveJSProperty("naturalHeight", 1400);
    await expect(page.locator("h1")).toBeVisible();
    await page.close();
  });
}

test("group sites go from a private draft to a real public page and back", async ({
  page,
  browser,
}) => {
  await page.goto("/#token=offline-console-test");
  await page.getByRole("link", { name: "群网站" }).click();
  await page.getByLabel("选择网站所属群").selectOption("30001");
  await page.getByRole("switch", { name: /开启群网站/ }).click({ force: true });
  const save = page.getByRole("button", { name: "保存网站设置" });
  await save.click();
  await page.getByRole("button", { name: "创建示例草稿" }).click();
  const inner = page.frameLocator('iframe[title="当前网站"]');
  expect(await inner.locator("body").evaluate(() => {
    try { return window.parent.document.title; } catch { return "isolated"; }
  })).toBe("isolated");
  await expect(inner.locator("h1")).toContainText("今晚");
  await inner.locator("button").click();
  await expect(inner.locator("#movie")).toHaveText("末班电车");
  const address = page.locator(".site-address a");
  const draft = await address.getAttribute("href");
  const outsider = await browser.newPage();
  expect(
    (await outsider.goto(new URL(draft!, page.url()).href))?.status(),
  ).toBe(200);
  await expect(outsider.locator("h1")).toBeVisible();
  expect(await outsider.evaluate(() => window.origin)).toBe("null");
  await page.screenshot({ path: "../.local/sites-desktop.png" });
  await page.getByRole("button", { name: "发布 v1" }).click();
  await expect(page.getByText("已发布 v1", { exact: true })).toBeVisible();
  expect((await outsider.reload())?.status()).toBe(404);
  const live = new URL((await address.getAttribute("href"))!, page.url()).href;
  await page.getByRole("button", { name: "查看源码" }).click();
  const editor = page.getByLabel("源代码");
  await editor.fill((await editor.inputValue()).replace("今晚，", "明晚，"));
  await page.getByRole("button", { name: "保存为草稿" }).click();
  await expect(inner.locator("h1")).toContainText("明晚");
  await outsider.goto(live);
  await expect(outsider.locator("h1")).toContainText(
    "今晚",
  );
  await page.getByRole("button", { name: "发布 v2" }).click();
  await page
    .locator(".site-version")
    .filter({ hasText: "v1" })
    .getByRole("button", { name: "恢复" })
    .click();
  await expect(inner.locator("h1")).toContainText("今晚");
  await page
    .getByRole("switch", { name: /访问需要密码/ })
    .click({ force: true });
  await page.getByLabel("网页访问密码").fill("sample-password");
  await save.click();
  await expect(page.getByText("网站设置已保存")).toBeVisible();
  await outsider.goto(live);
  await outsider.locator("input").fill("sample-password");
  await outsider.locator("button").click();
  await expect(outsider.locator("h1")).toContainText(
    "明晚",
  );
  await page.setViewportSize({ width: 375, height: 810 });
  await page.screenshot({ path: "../.local/sites-mobile.png" });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(375);
  await page.getByLabel("选择网站所属群").selectOption("30002");
  await expect(
    page.getByRole("switch", { name: /开启群网站/ }),
  ).not.toBeChecked();
  await outsider.close();
});

test("a custom domain reports DNS progress and a public landing page before publication", async ({ page }) => {
  await page.goto("/#token=offline-console-test");
  await page.getByRole("link", { name: "群网站" }).click();
  await page.getByLabel("选择网站所属群").selectOption("30002");
  await page.getByRole("switch", { name: /开启群网站/ }).click({ force: true });
  await expect(page.getByText(/A 记录指向 203\.0\.113\.8/)).toBeVisible();
  await page.getByPlaceholder("club.example.org").fill("new.example.org");
  const save = page.getByRole("button", { name: "保存网站设置" });
  await save.click();
  await expect(page.getByText(/正在检查域名/)).toBeVisible();
  await page.getByPlaceholder("club.example.org").fill("club.example.org");
  await save.click();
  await expect(page.getByRole("link", { name: /HTTPS 已就绪/ })).toHaveAttribute("href", "https://club.example.org/");
  await expect(page.getByText(/访客只看到内置示例页/)).toBeVisible();
});
