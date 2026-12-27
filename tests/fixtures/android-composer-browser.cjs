// Run with tests/test_stopped_message_edit.py --browser-script tests/fixtures/android-composer-browser.cjs
// --hold-all-model-calls --expected-calls 2 --evidence-name android-composer-qa
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require(process.env.MDO_PLAYWRIGHT_PATH || "playwright");

(async () => {
  const [origin, dir] = process.argv.slice(2);
  const browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 412, height: 860 }, hasTouch: true, locale: "zh-CN" });
  const writes = [], actions = [], errors = [];
  const calls = () => (fs.readFileSync(dir + "/runtime.log", "utf8").match(/EDIT_MODEL_CALL=/g) || []).length;
  async function waitForCall(count) {
    for (let i = 0; i < 120 && calls() < count; ++i) await page.waitForTimeout(50);
    assert.equal(calls(), count);
  }
  try {
    page.setDefaultTimeout(10000);
    page.on("pageerror", error => errors.push(String(error)));
    await page.addInitScript(() => { window.XsPlatform = { languages: () => "zh-CN" }; });
    await page.route("**/*", async route => {
      const request = route.request(), url = new URL(request.url());
      if (url.origin !== origin) return route.abort();
      if (request.method() === "GET" && url.pathname === "/api/v1/settings") {
        const response = await route.fetch(), json = await response.json();
        json.data.composer.submit_mode = "guide";
        return route.fulfill({ response, json });
      }
      if (request.method() === "POST") {
        if (url.pathname.endsWith("/queue")) writes.push(request.postDataJSON());
        if (url.pathname.endsWith("/queue/actions")) actions.push(request.postDataJSON());
      }
      return route.continue();
    });
    await page.goto(origin + "/#/projects/edit-qa/sessions/stopped-edit");
    await page.waitForFunction(() => Boolean(window.mdo));
    const dismiss = page.getByRole("button", { name: "不再提示", exact: true });
    if (await dismiss.isVisible()) await dismiss.click();
    const input = page.locator("#prompt"), arrow = page.locator('#send[data-action="send"]:enabled');
    const stop = page.locator('#send[data-action="stop"]:enabled');
    const steer = text => page.locator("#prompt-queue-list li").filter({ hasText: text })
      .getByRole("button", { name: "引导", exact: true });
    async function append(text) {
      await input.fill(text);
      await arrow.tap();
      await steer(text).waitFor();
      await stop.waitFor();
    }
    assert.equal(await input.getAttribute("enterkeyhint"), "enter");
    assert.equal(await page.locator("#setting-submit-mode").evaluate(el => el.hidden), true);
    assert.equal(await page.locator("#shortcut-enter-description").textContent(), "输入换行");
    await input.fill("第一行");
    await arrow.waitFor();
    // The settings form is lazy. Check the same live preference the composer reads.
    assert.equal(await page.evaluate(async () =>
      (await import("/js/state/settings.js")).settingsStore.get().data.composer.submit_mode), "guide");
    await input.press("Enter");
    await page.keyboard.insertText("第二行");
    assert.equal(await input.inputValue(), "第一行\n第二行");
    assert.equal(writes.length, 0);
    await arrow.tap();
    await stop.waitFor();
    await waitForCall(1);
    assert.equal(writes[0].text, "第一行\n第二行");

    await input.fill("稍后处理");
    await input.press("Enter");
    assert.equal(await input.inputValue(), "稍后处理\n");
    await input.press("Control+Enter");
    assert.equal(writes.length, 1);
    await append("稍后处理");
    await append("现在引导");
    assert.deepEqual(writes.map(body => body.text), ["第一行\n第二行", "稍后处理", "现在引导"]);
    assert.equal(actions.length, 0);
    assert.equal(calls(), 1);
    await steer("现在引导").tap();
    await waitForCall(2);
    assert.deepEqual(actions.map(a => [a.kind, a.item]), [["steer", writes[2].id]]);
    await stop.tap();
    await page.locator('#send[data-action="resume"]:enabled').waitFor();
    await input.fill("暂停后排队");
    await arrow.waitFor();
    assert.equal(await arrow.getAttribute("aria-label"), "加入待发送队列");
    await arrow.tap();
    await steer("暂停后排队").waitFor();
    assert.equal(writes.length, 4);
    for (const body of writes) {
      assert.equal(body.first, false);
      assert.equal(body.priority, false);
      assert.ok(!body.resume_stopped);
    }
    assert.equal(actions.length, 1);
    assert.deepEqual(errors, []);
    fs.writeFileSync(dir + "/browser.json", JSON.stringify({ passed: true, queued: writes.length, manualSteers: actions.length }));
    console.log("PASS Android newline, FIFO queue, explicit steering, paused queue preserved");
  } catch (error) {
    console.error({ errors, writes: writes.length, actions: actions.length, calls: calls() });
    await page.screenshot({ path: dir + "/failure.png" });
    throw error;
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
