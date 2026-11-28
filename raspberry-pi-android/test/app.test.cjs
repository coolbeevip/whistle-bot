// SPDX-License-Identifier: Apache-2.0
const {test} = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

test("camera, lidar and press-to-drive over the Pi service contract", async t => {
  const browser = await chromium.launch({channel:process.env.CHROME_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:390,height:844}});
  const app = "http://whistle-pi.localhost";
  await page.route(app + "/**", route => {
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    return route.fulfill({path:path.join(__dirname,"../www",file)});
  });
  await page.route("http://raspberrypi.local:8080/frame.jpg?**", route => route.fulfill({
    contentType:"image/jpeg", path:path.join(__dirname,"fixtures/camera.jpg")
  }));
  let socket, interval;
  const packets = [];
  t.after(() => clearInterval(interval));
  await page.routeWebSocket("ws://raspberrypi.local:8080/control", peer => {
    socket = peer;
    peer.onMessage(raw => packets.push(JSON.parse(raw)));
    interval = setInterval(() => peer.send(JSON.stringify({
      ticket:performance.now()/1000, online:true, lidar:{status:"live",sectors_mm:{front:400}}
    })), 100);
  });
  await page.goto(app);
  await page.getByLabel("Hostname or IP address").fill("raspberrypi.local");
  await page.getByText("Connect",{exact:true}).click();
  await page.locator("#cameraState").getByText("Live").waitFor();
  await page.locator("#front").getByText("400 mm").waitFor();
  const key = page.getByRole("button",{name:"Forward"});
  await key.hover();
  await page.mouse.down();
  await page.waitForTimeout(230);
  await page.mouse.up();
  await page.waitForTimeout(120);
  assert.equal(packets[0].op,"down");
  assert.ok(packets.some(p => p.op === "hold"));
  assert.equal(packets.at(-1).op,"up");
  await page.setViewportSize({width:844,height:390});
  await page.locator("#rotate").waitFor();
  assert.ok(await key.isDisabled());
  clearInterval(interval);
  socket.close();
  await page.getByText("Disconnected. Connect again to resume.").waitFor();
  assert.ok(await page.locator("#console").isHidden());
});
