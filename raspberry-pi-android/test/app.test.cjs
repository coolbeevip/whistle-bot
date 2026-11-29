// SPDX-License-Identifier: Apache-2.0
const {test} = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

test("inspect a route, drive, record an issue and reopen the report", async t => {
  const browser = await chromium.launch({channel:process.env.CHROME_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:844,height:390}});
  const app = "http://whistle-pi.localhost";
  await page.route(app + "/**", route => {
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    return route.fulfill({path:path.join(__dirname,"../www",file)});
  });
  await page.route("http://raspberrypi.local:8080/frame.jpg?**", route => route.fulfill({
    headers:{"Access-Control-Allow-Origin":app}, contentType:"image/jpeg", path:path.join(__dirname,"fixtures/camera.jpg")
  }));
  let socket, interval;
  const packets = [];
  t.after(() => clearInterval(interval));
  await page.routeWebSocket("ws://raspberrypi.local:8080/control", peer => {
    socket = peer;
    peer.onMessage(raw => packets.push(JSON.parse(raw)));
    interval = setInterval(() => peer.send(JSON.stringify({
      ticket:performance.now()/1000, online:true, demo:true, pilot_camera:true, lidar:{status:"live",sectors_mm:{front:400}}
    })), 100);
  });
  await page.goto(app);
  await page.getByRole("button",{name:"连接设备"}).click();
  await page.getByLabel("树莓派地址").fill("raspberrypi.local");
  await page.getByText("连接",{exact:true}).click();
  await page.locator("#deviceSheet").waitFor({state:"hidden"});
  await page.locator("#homeCamera #view img").waitFor();
  await page.getByRole("button",{name:"放大实时画面"}).click();
  await page.locator("#largeCamera #view img").waitFor();
  assert.equal(await page.getByRole("button",{name:"前进"}).count(),0);
  await page.locator("#cameraSheet .close").click();
  await page.locator("#homeCamera #view img").waitFor();
  assert.deepEqual(packets,[]);
  await page.getByRole("button",{name:"手动驾驶"}).click();
  await page.locator("#driveCamera #view img").waitFor();
  const camera = await page.locator("#driveCamera").boundingBox();
  assert.deepEqual(camera,{x:0,y:0,width:844,height:390});
  for (const button of await page.locator("#pad button").all()) {
    assert.ok(await button.evaluate(el => {
      const r = el.getBoundingClientRect();
      return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2) === el;
    }));
  }
  await page.getByRole("button",{name:"巡检首页"}).click();
  await page.locator("#start").click();
  await page.locator("#cameraState").getByText("实时").waitFor();
  await page.locator("summary").click();
  await page.locator("#front").getByText("400 mm").waitFor();
  const key = page.getByRole("button",{name:"前进"});
  await key.hover();
  await page.mouse.down();
  await page.waitForTimeout(230);
  await page.mouse.up();
  await page.waitForTimeout(120);
  assert.equal(packets[0].op,"down");
  assert.ok(packets.some(p => p.op === "hold"));
  assert.equal(packets.at(-1).op,"up");
  await page.setViewportSize({width:390,height:844});
  await page.locator("#rotate").waitFor();
  assert.ok(await key.isDisabled());
  await page.setViewportSize({width:844,height:390});
  await page.locator("#assessment").click();
  await page.locator("#normal").click();
  await page.locator("#liveTitle").getByText("厨房").waitFor();
  await page.locator("#assessment").click();
  await page.locator("#note").fill("水槽旁有水");
  await page.locator("#issue").click();
  await page.locator("#liveTitle").getByText("玄关").waitFor();
  await page.locator("#assessment").click();
  await page.locator("#normal").click();
  await page.locator("#reportBody").getByText("水槽旁有水").waitFor();
  assert.ok(await page.locator("#reportBody img").count() > 0);
  clearInterval(interval);
  socket.close();
  await page.locator("#device").getByText("连接设备").waitFor();
  await page.reload();
  await page.locator("#recent button").click();
  assert.ok(await page.locator("#reportBody").getByText("厨房 · 异常").isVisible());
});
