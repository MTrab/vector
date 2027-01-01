const assert = require("node:assert/strict");
const { after, before, test } = require("node:test");
const path = require("node:path");
const { chromium } = require("playwright");

let browser;
before(async () => {
  browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}),
  });
});
after(async () => browser?.close());

async function openCard(t, options = {}) {
  const context = await browser.newContext(options);
  t.after(() => context.close());
  const page = await context.newPage();
  await page.setContent('<style>vector-control-card { width: 360px; }</style>');
  await page.addScriptTag({
    path: path.resolve(__dirname, "../../custom_components/vector/www/vector-control-card.js"),
  });
  await page.evaluate(() => {
    window.calls = [];
    window.pending = [];
    window.callTimes = [];
    window.fastAck = false;
    window.stopFails = false;
    window.resolveMovement = () => window.pending.shift()?.resolve();
    window.rejectMovement = () => window.pending.shift()?.reject(new Error("Movement failed"));
    const card = document.createElement("vector-control-card");
    card.setConfig({ device_id: "robot-a" });
    card.hass = {
      connected: true,
      services: { vector: { drive_wheels: {}, move_head: {}, move_lift: {}, stop_all_motors: {} } },
      callService(domain, service, data) {
        window.calls.push({ domain, service, data });
        window.callTimes.push(performance.now());
        if (service === "stop_all_motors") {
          return window.stopFails ? Promise.reject(new Error("Stop failed")) : Promise.resolve();
        }
        if (window.fastAck) return Promise.resolve();
        return new Promise((resolve, reject) => window.pending.push({ resolve, reject }));
      },
    };
    window.card = card;
    card.shadowRoot.addEventListener("pointerdown", (event) => { window.pointerId = event.pointerId; }, true);
    document.body.append(card);
  });
  return page;
}

async function calls(page) {
  return page.evaluate(() => window.calls);
}

async function waitForCalls(page, count) {
  await page.waitForFunction((expected) => window.calls.length >= expected, count);
}

async function pressJoystick(page) {
  const box = await page.locator("vector-control-card .pad").boundingBox();
  assert.ok(box);
  await page.mouse.move(box.x + box.width * 0.9, box.y + box.height * 0.2);
  await page.mouse.down();
  await waitForCalls(page, 1);
  return box;
}

function assertStop(call, deviceId = "robot-a") {
  assert.deepEqual(call, { domain: "vector", service: "stop_all_motors", data: { device_id: deviceId } });
}

async function assertNoMoreCalls(page, count) {
  await page.waitForTimeout(280);
  assert.equal((await calls(page)).length, count);
}

test("joystick sends one bounded pulse at a time; release stops even during a pending pulse", async (t) => {
  const page = await openCard(t);
  await pressJoystick(page);
  const first = (await calls(page))[0];
  assert.equal(first.domain, "vector");
  assert.equal(first.service, "drive_wheels");
  assert.equal(first.data.device_id, "robot-a");
  assert.equal(first.data.duration, 0.2);
  assert.ok(Math.abs(first.data.left_wheel_mmps) <= 50);
  assert.ok(Math.abs(first.data.right_wheel_mmps) <= 50);
  assert.ok(first.data.left_wheel_mmps > first.data.right_wheel_mmps);
  await assertNoMoreCalls(page, 1);
  await page.evaluate(() => window.resolveMovement());
  await waitForCalls(page, 2);
  assert.equal((await calls(page))[1].service, "drive_wheels");
  await page.mouse.up();
  await waitForCalls(page, 3);
  assertStop((await calls(page))[2]);
  await page.evaluate(() => window.resolveMovement());
  await assertNoMoreCalls(page, 3);
});

test("neutral joystick stops and does not send new motion until the pointer leaves neutral", async (t) => {
  const page = await openCard(t);
  const box = await pressJoystick(page);
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await waitForCalls(page, 2);
  assertStop((await calls(page))[1]);
  await page.evaluate(() => window.resolveMovement());
  await assertNoMoreCalls(page, 2);
  await page.mouse.move(box.x + box.width * 0.8, box.y + box.height / 2);
  await waitForCalls(page, 3);
  assert.equal((await calls(page))[2].service, "drive_wheels");
  await page.mouse.up();
  await waitForCalls(page, 4);
  assertStop((await calls(page))[3]);
});

for (const [name, cancel] of [
  ["pointer cancellation", () => window.card.shadowRoot.querySelector(".pad").dispatchEvent(
    new PointerEvent("pointercancel", { pointerId: window.pointerId, bubbles: true, composed: true }))],
  ["lost pointer capture", () => window.card.shadowRoot.querySelector(".pad").dispatchEvent(
    new PointerEvent("lostpointercapture", { pointerId: window.pointerId }))],
  ["window blur", () => window.dispatchEvent(new Event("blur"))],
  ["page hide", () => window.dispatchEvent(new Event("pagehide"))],
  ["hidden document", () => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
  }],
  ["card removal", () => window.card.remove()],
  ["device reconfiguration", () => window.card.setConfig({ device_id: "robot-b" })],
  ["connection loss", () => window.card.hass = { ...window.card._hass, connected: false }],
  ["explicit stop", () => window.card.shadowRoot.querySelector(".stop").click()],
]) {
  test(`${name} stops immediately and suppresses a late completion`, async (t) => {
    const page = await openCard(t);
    await pressJoystick(page);
    await page.evaluate(cancel);
    await waitForCalls(page, 2);
    assertStop((await calls(page))[1]);
    await page.evaluate(() => window.resolveMovement());
    await assertNoMoreCalls(page, 2);
    await page.mouse.up();
  });
}

test("head and lift keyboard controls use bounded speeds and stop on key release", async (t) => {
  const page = await openCard(t);
  for (const [motion, service, speed] of [
    ["head_up", "move_head", 1], ["head_down", "move_head", -1],
    ["lift_up", "move_lift", 1], ["lift_down", "move_lift", -1],
  ]) {
    const button = page.locator(`vector-control-card [data-motion="${motion}"]`);
    await button.focus();
    const count = (await calls(page)).length;
    await page.keyboard.down("Space");
    await waitForCalls(page, count + 1);
    assert.deepEqual((await calls(page))[count], {
      domain: "vector", service, data: { device_id: "robot-a", speed_rad_per_sec: speed, duration: 0.2 },
    });
    await page.keyboard.up("Space");
    await waitForCalls(page, count + 2);
    assertStop((await calls(page))[count + 1]);
    await page.evaluate(() => window.resolveMovement());
    await assertNoMoreCalls(page, count + 2);
  }
});

test("touch hold starts a pulse and touch cancellation stops", async (t) => {
  const page = await openCard(t, { hasTouch: true, viewport: { width: 400, height: 800 } });
  const session = await page.context().newCDPSession(page);
  const box = await page.locator("vector-control-card .pad").boundingBox();
  await session.send("Input.dispatchTouchEvent", {
    type: "touchStart", touchPoints: [{ x: box.x + box.width / 2, y: box.y + box.height * 0.2 }],
  });
  await waitForCalls(page, 1);
  assert.ok((await calls(page))[0].data.left_wheel_mmps > 0);
  await session.send("Input.dispatchTouchEvent", { type: "touchCancel", touchPoints: [] });
  await waitForCalls(page, 2);
  assertStop((await calls(page))[1]);
  await page.evaluate(() => window.resolveMovement());
  await assertNoMoreCalls(page, 2);
});

test("movement failure stops, reports the error and does not retry", async (t) => {
  const page = await openCard(t);
  await pressJoystick(page);
  await page.evaluate(() => window.rejectMovement());
  await waitForCalls(page, 2);
  assertStop((await calls(page))[1]);
  assert.match(await page.locator("vector-control-card .status").textContent(), /Movement failed/);
  await assertNoMoreCalls(page, 2);
  await page.mouse.up();
});

test("an unconfirmed stop is reported and no movement resumes", async (t) => {
  const page = await openCard(t);
  await pressJoystick(page);
  await page.evaluate(() => window.stopFails = true);
  await page.mouse.up();
  await waitForCalls(page, 2);
  await page.waitForFunction(() => window.card.shadowRoot.querySelector(".status").textContent.includes("Stop not confirmed"));
  await page.evaluate(() => window.resolveMovement());
  await assertNoMoreCalls(page, 2);
});

test("no motion is sent without registered expert services", async (t) => {
  const page = await openCard(t);
  await page.evaluate(() => window.card.hass = { ...window.card._hass, services: {} });
  const box = await page.locator("vector-control-card .pad").boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height * 0.2);
  await page.mouse.down();
  await assertNoMoreCalls(page, 0);
  await page.mouse.up();
});


test("quick acknowledgements still produce paced pulses, not a tight request loop", async (t) => {
  const page = await openCard(t);
  await page.evaluate(() => window.fastAck = true);
  await pressJoystick(page);
  await waitForCalls(page, 3);
  await page.mouse.up();
  const requestTimes = await page.evaluate(() => window.callTimes.slice(0, 3));
  // Allow for browser timer granularity; our intended minimum interval is 200 ms.
  assert.ok(requestTimes[1] - requestTimes[0] >= 180);
  assert.ok(requestTimes[2] - requestTimes[1] >= 180);
  const count = (await calls(page)).length;
  assertStop((await calls(page))[count - 1]);
  await assertNoMoreCalls(page, count);
});

test("keyboard joystick drives only while an arrow key is held", async (t) => {
  const page = await openCard(t);
  await page.locator("vector-control-card .pad").focus();
  await page.keyboard.down("ArrowUp");
  await waitForCalls(page, 1);
  assert.deepEqual((await calls(page))[0], {
    domain: "vector", service: "drive_wheels",
    data: { device_id: "robot-a", left_wheel_mmps: 50, right_wheel_mmps: 50, duration: 0.2 },
  });
  await page.keyboard.up("ArrowUp");
  await waitForCalls(page, 2);
  assertStop((await calls(page))[1]);
  await page.evaluate(() => window.resolveMovement());
  await assertNoMoreCalls(page, 2);
});
