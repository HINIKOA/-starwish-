// Run against an isolated StarWish server (synthetic STARWISH_SOUL_DIR).
// STARWISH_BROWSER_MODULE may point to a local Playwright installation.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.STARWISH_BROWSER_MODULE || "playwright");
const base = process.env.STARWISH_TEST_URL || "http://127.0.0.1:8765";

async function checkButtons(page, label) {
  const outside = await page.locator("button:visible").evaluateAll((buttons) => {
    const failures = [];
    for (const button of buttons) {
      const box = button.getBoundingClientRect();
      const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (!node.textContent.trim()) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        if (Array.from(range.getClientRects()).some((r) => r.width && r.height &&
            (r.left < box.left - 1 || r.right > box.right + 1 ||
             r.top < box.top - 1 || r.bottom > box.bottom + 1))) {
          failures.push(button.textContent.trim());
          break;
        }
      }
    }
    return failures;
  });
  assert.deepEqual(outside, [], label + ": text outside a button");
}

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.STARWISH_CHROMIUM || undefined,
    headless: true,
    args: ["--disable-gpu"],
  });
  try {
    const page = await browser.newPage();
    await page.goto(base);
    const chooser = page.locator("#swLanguageDialog");
    await chooser.waitFor({state:"visible"});
    await page.keyboard.press("Escape");
    assert.equal(await chooser.isVisible(), true);
    await checkButtons(page, "first-run chooser");
    await Promise.all([page.waitForNavigation(), chooser.getByRole("button", {name:"English",exact:true}).click()]);
    await chooser.waitFor({state:"hidden"});
    assert.equal(await page.locator("html").getAttribute("lang"), "en");
    await page.reload();
    assert.equal(await chooser.isVisible(), false);
    assert.equal(await page.locator("html").getAttribute("lang"), "en");

    for (const viewport of [{width:1360,height:860},{width:960,height:640},{width:430,height:780}]) {
      await page.setViewportSize(viewport);
      for (const [route, title] of [
        ["/", "Memory Map"], ["/core", "Core Memory"], ["/skills", "Skills"],
        ["/eye", "Cosmic Eye"], ["/graphflow", "Code Workspace"],
      ]) {
        await page.goto(base + route);
        await page.locator(".sw-language-control").waitFor();
        assert.ok((await page.title()).includes(title), route);
        assert.equal(await chooser.isVisible(), false, route);
        await checkButtons(page, route + " width " + viewport.width);
        if (route === "/") {
          await page.locator('[data-panel="settings"]').click();
          const provider = page.locator("#setWin button[data-p='providers']");
          await provider.waitFor();
          assert.match(await provider.innerText(), /Model Services/);
          await checkButtons(page, "Settings width " + viewport.width);
          await page.locator("#swClose").click();
        }
      }
      console.log("English layouts:", viewport.width, "px");
    }

    await page.setViewportSize({width:960,height:640});
    await page.goto(base);
    await page.locator('[data-panel="add"]').click();
    await page.locator("#aContent").fill("保存");
    await page.locator("#aMerge").uncheck();
    assert.equal(await page.locator("#aImp").inputValue(), "3");
    const written = page.waitForResponse((r) => r.url().endsWith("/api/stars") && r.request().method() === "POST");
    await page.getByRole("button",{name:"Save",exact:true}).click();
    const result = await written;
    assert.equal(result.ok(), true);
    const created = await result.json();
    const stored = await page.request.get(base + "/api/stars/" + created.id);
    assert.equal((await stored.json()).content, "保存");

    // A separate clean browser profile independently selects Chinese.
    const chinese = await browser.newPage();
    await chinese.goto(base);
    await chinese.locator("#swLanguageDialog").getByRole("button",{name:"简体中文",exact:true}).click();
    await chinese.reload();
    assert.equal(await chinese.locator("html").getAttribute("lang"), "zh-CN");
    assert.equal(await chinese.locator("#swLanguageDialog").isVisible(), false);
    assert.equal(await chinese.locator('[data-panel="settings"]').innerText(), "设置");
    await chinese.locator(".sw-language-control").click();
    await Promise.all([chinese.waitForNavigation(),chinese.locator("#swLanguageDialog").getByRole("button",{name:"English",exact:true}).click()]);
    assert.equal(await chinese.locator("html").getAttribute("lang"), "en");
    console.log("Passed first launch, persistence, switching, English button bounds, and unmodified memory text.");
  } finally { await browser.close(); }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
