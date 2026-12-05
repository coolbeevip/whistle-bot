// SPDX-License-Identifier: Apache-2.0
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {chromium} = require("playwright");

test("watch, reserve, steer without camera frames and reopen a patrol report", {timeout:45000}, async t => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(),"pilot-camera-"));
  t.after(() => fs.rmSync(temp,{recursive:true,force:true}));
  const clock = path.join(temp,"timestamp");
  const bench = spawn(process.env.PYTHON || "python3", ["-u",path.join(__dirname,"demo.py"),"--port","0","--lidar","--frame-clock",clock],
    {stdio:["ignore","pipe","inherit"]});
  t.after(() => bench.kill());
  const base = await new Promise((resolve,reject) => {
    let output = "";
    bench.stdout.on("data", chunk => {
      output += chunk;
      const address = output.match(/http:\/\/127\.0\.0\.1:\d+/);
      if (address) resolve(address[0]);
    });
    bench.once("error",reject);
    bench.once("exit",code => reject(Error("Bench exited: " + code)));
  });
  const browser = await chromium.launch({channel:process.env.CHROME_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:844,height:390}});
  const packets = [];
  let control;
  page.on("websocket", ws => {
    control = ws;
    ws.on("framesent", ({payload}) => packets.push(JSON.parse(payload)));
  });
  async function connect(tab, withCamera = true) {
    await tab.goto(base);
    await tab.locator("#connectCenter").click();
    await tab.getByLabel("树莓派地址").fill(new URL(base).host);
    await tab.getByText("连接",{exact:true}).click();
    if (!withCamera) return;
    await tab.locator("#driveCamera #view img").waitFor();
    assert.equal(await tab.locator("#cameraState").innerText(),"640 × 360");
  }
  await connect(page);
  const scan = page.locator("#lidarScan");
  await scan.waitFor();
  const miniScan = await scan.boundingBox();
  await page.getByRole("button", {name:"将雷达切到主画面"}).click();
  const mainScan = await scan.boundingBox();
  const miniCamera = await page.locator("#driveCamera").boundingBox();
  assert.ok(mainScan.width >= 840 && mainScan.height >= 385);
  assert.deepEqual(miniCamera, miniScan);
  assert.deepEqual(await page.locator("#swapView").boundingBox(), miniScan);
  assert.equal(await page.locator("#driveCamera #view img").evaluate(img => getComputedStyle(img).objectFit), "contain");
  await page.getByRole("button", {name:"将摄像头切到主画面"}).click();
  assert.deepEqual(await scan.boundingBox(), miniScan);
  assert.ok(await scan.evaluate(canvas => {
    const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
    for (let i = 0; i < pixels.length; i += 4) {
      if (pixels[i] === 137 && pixels[i + 1] === 255 && pixels[i + 2] === 205) return true;
    }
    return false;
  }), "live returns are painted on the mini scan");
  assert.equal(await page.locator("#patrolProgress").isHidden(),true);
  await page.waitForFunction(() => !document.querySelector("#pad").disabled);
  assert.equal(packets.some(p=>p.op==="down"),false);
  const visitor = await browser.newPage({viewport:{width:844,height:390}});
  await visitor.route("**/frame.jpg?**", route => route.fulfill({status:503,body:"No camera"}));
  await connect(visitor, false);
  const pad = page.locator("#pad");
  await pad.waitFor();
  await visitor.waitForFunction(() => document.querySelector("#pad").disabled);
  const box = await pad.boundingBox();
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  await page.mouse.move(x,box.y+10);
  await page.mouse.down();
  const moving = ({payload}) => !JSON.parse(payload).settled;
  await control.waitForEvent("framereceived", {predicate:moving, timeout:2000});
  await page.getByRole("button", {name:"G3", exact:true}).evaluate(button => button.click());
  const download = page.waitForEvent("download");
  await page.locator("#shutter").evaluate(button => {
    const box = button.getBoundingClientRect();
    button.dispatchEvent(new PointerEvent("pointerup", {button:0, pointerType:"touch",
      isPrimary:false, clientX:box.x + box.width/2, clientY:box.y + box.height/2}));
  });
  const photo = await download;
  assert.deepEqual(fs.readFileSync(await photo.path()), fs.readFileSync(path.join(__dirname,"fixtures","camera.jpg")));
  const start = performance.now();
  while (performance.now() - start < 500) {
    const status = JSON.parse((await control.waitForEvent("framereceived", {timeout:2000})).payload);
    assert.equal(status.settled,false,"holding the direction key must sustain motion");
  }
  await page.mouse.move(box.x+10,y);
  await page.mouse.up();
  assert.deepEqual(packets.filter(p=>p.op==="down").map(p=>p.direction),["forward"]);
  await page.mouse.down();
  const leftUp = control.waitForEvent("framesent", ({payload}) => JSON.parse(payload).op === "up" && JSON.parse(payload).direction === "left");
  await page.mouse.up();
  await leftUp;
  assert.deepEqual(packets.filter(p=>["up","down"].includes(p.op)).map(p=>[p.op,p.direction]),
    [["down","forward"],["up","forward"],["down","left"],["up","left"]]);
  assert.deepEqual(packets.filter(p=>p.op==="down").map(p=>p.gear),["gear1","gear3"]);
  assert.ok(packets.filter(p=>p.op==="hold").every(p=>p.gear === undefined));
  assert.equal(await visitor.locator("#pad button").first().isDisabled(),true);
  await page.mouse.move(x,box.y+10);
  await page.mouse.down();
  fs.writeFileSync(clock,"42");
  await page.locator("#frameWarning").waitFor();
  assert.equal(await pad.locator("button").first().isEnabled(),true);
  assert.equal(await page.locator("#shutter").isDisabled(),true);
  await control.waitForEvent("framereceived", {predicate:moving, timeout:2000});
  const downs = packets.filter(p=>p.op==="down").length;
  fs.unlinkSync(clock);
  await page.locator("#frameWarning").waitFor({state:"hidden"});
  await page.mouse.move(box.x+10,y);
  await page.mouse.up();
  assert.equal(packets.filter(p=>p.op==="down").length,downs);
  await page.locator("#exitDrive").click();
  await visitor.waitForFunction(() => !document.querySelector("#pad").disabled);
  assert.equal(await visitor.locator("#shutter").isDisabled(),true);
  await visitor.close();
  await page.locator("#menu .close").click();
  await page.waitForFunction(() => !document.querySelector("#pad").disabled);
  await page.locator("#exitDrive").click();
  await page.getByRole("button",{name:"地图与巡检"}).click();
  await page.locator("#start").click();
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
  await page.reload();
  await page.locator("#exitDrive").click();
  await page.locator("#menu [data-target=reports]").click();
  await page.locator("#reports button").click();
  assert.ok(await page.locator("#reportBody").getByText("厨房 · 异常").isVisible());

  fs.writeFileSync(clock,"100");
  const timed = await browser.newPage({viewport:{width:844,height:390}});
  await timed.clock.install({time:new Date("2026-11-29T12:00:00Z")});
  await timed.clock.pauseAt(new Date("2026-11-29T12:00:01Z"));
  const link = timed.waitForEvent("websocket");
  await connect(timed);
  await timed.locator("#pad:enabled").waitFor();
  await timed.clock.runFor(250);
  await (await link).waitForEvent("framereceived");
  await timed.clock.runFor(249);
  assert.equal(await timed.locator("#pad button").first().isEnabled(),true);
  assert.equal(await timed.locator("#frameWarning").isHidden(),true);
  await timed.clock.runFor(1);
  assert.equal(await timed.locator("#frameWarning").isVisible(),true);
  assert.equal(await timed.locator("#pad button").first().isEnabled(),true);
  await timed.clock.resume();
  await timed.close();
  await page.close();
});
