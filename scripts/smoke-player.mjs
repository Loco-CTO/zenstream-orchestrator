import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { randomBytes } from "node:crypto";
import { setTimeout as wait } from "node:timers/promises";
import assert from "node:assert/strict";
const [web, origin, metadata, directory] = process.argv.slice(2);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const { chromium } = createRequire(resolve(web, "package.json"))("playwright");
const password = randomBytes(20).toString("hex");
const browser = await chromium.launch({
  args: ["--autoplay-policy=no-user-gesture-required"],
});
const page = await browser.newPage({ ignoreHTTPSErrors: false });
const log = [];
page.on("response", (r) => {
  if (!r.ok() && r.status() !== 304)
    log.push([new URL(r.url()).pathname, r.status()]);
});
page.on("pageerror", (e) =>
  console.log("browser error", e.message.slice(0, 110)),
);
page.on("websocket", (s) => console.log("WS", new URL(s.url()).pathname));
try {
  await page.goto(origin + "/");
  await page.waitForURL("**/admin/setup/", { timeout: 18000 });
  async function submit(entries) {
    for (const [key, value] of Object.entries(entries))
      await page.locator('input[name="' + key + '"]').fill(value);
    await page.locator("button[type=submit]").click();
  }
  await submit({
    code: readFileSync(join(metadata, ".zenstream-setup-code"), "utf8").trim(),
    username: "owner",
    password,
    confirmation: password,
  });
  await submit({ name: "Fixture", directory });
  await page.getByText("Finish setup", { exact: true }).click();
  await page.waitForURL("**/admin/");
  console.log("Setup via root, claim, library, admin OK");
  const api = async (path, body) => {
    const r = await page.request.fetch(origin + "/api/" + path, {
      method: body ? "POST" : "GET",
      headers: { Origin: origin },
      data: body,
    });
    if (!r.ok()) throw Error(path.split("?")[0] + " " + r.status());
    return r.json();
  };
  const id = (await api("admin/libraries"))[0].id;
  const invite = await api("admin/invites", { libraryIds: [id] });
  const viewer = {
    username: "viewer",
    password: randomBytes(20).toString("hex"),
  };
  await api("user/register", { invite: invite.token, ...viewer });
  await page.goto(origin + "/");
  await page.locator("input[autocomplete=username]").fill(viewer.username);
  await page.locator("input[type=password]").fill(viewer.password);
  await page.locator("button[type=submit]").click();
  await page
    .locator("input[autocomplete=username]")
    .waitFor({ state: "detached" });
  console.log("Viewer logged in via Web");
  let item;
  for (let n = 0; n < 50; n++) {
    item = (await api("catalog/items?libraryId=" + id)).items?.[0];
    if (item) break;
    await wait(1000);
  }
  assert(item, "Scan did not return a movie");
  console.log("Movie found", item.type);
  await page.goto(origin + "/show/" + item.id);
  await page.reload();
  await page
    .getByRole("button", { name: /^play$/i })
    .first()
    .click({ timeout: 12000 });
  await page.waitForFunction(
    () =>
      Array.from(document.querySelectorAll("video")).some(
        (v) => v.currentTime > 0.35 && v.videoWidth > 0,
      ),
    undefined,
    { timeout: 35000 },
  );
  console.log(
    "Rendered frames",
    await page
      .locator("video")
      .first()
      .evaluate((v) => [v.currentTime, v.videoWidth, v.videoHeight]),
  );
  const src = await page
    .locator("video")
    .first()
    .evaluate((v) => v.currentSrc);
  if (src.startsWith(origin + "/")) {
    const r = await page.request.get(src, {
      headers: { range: "bytes=0-511" },
    });
    console.log("Range", r.status(), r.headers()["content-range"]);
    assert.equal(r.status(), 206);
  }
  console.log("Web playback passed");
} catch (error) {
  console.log(
    "Failed on",
    new URL(page.url()).pathname,
    log.slice(-9),
    await page.locator("h1,[role=alert]").allTextContents(),
  );
  throw error;
} finally {
  await browser.close();
}
