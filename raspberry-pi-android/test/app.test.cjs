// SPDX-License-Identifier: Apache-2.0
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {chromium} = require("playwright");

test("watch, reserve, steer without camera frames and navigate between maps and driving", {timeout:45000}, async t => {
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
    await tab.getByText("已连接",{exact:true}).waitFor();
    await tab.getByRole("button",{name:"返回"}).click();
    if (!withCamera) return;
    await tab.locator("#driveCamera #view img").waitFor();
    assert.equal(await tab.locator("#cameraState").innerText(),"640 × 360");
  }
  await connect(page);
  assert.equal(await page.locator(".sensor-tools > :first-child").getAttribute("id"), "roverBattery");
  const batteryIcon = await page.locator("#roverBattery svg").boundingBox();
  assert.ok(batteryIcon && batteryIcon.width >= 22 && batteryIcon.height >= 22);
  assert.ok(await page.locator(".sensor-tools, .sensor-tools .sensor-label").evaluateAll(
    nodes => nodes.every(node => getComputedStyle(node).backgroundColor === "rgba(0, 0, 0, 0)")));
  assert.deepEqual(await page.locator(".sensor-tools .sensor-label").allTextContents(), ["BASE", "LiDAR", "IMU"]);
  await page.locator("#imuToggle").click();
  assert.ok(await page.locator("#imuStatus").isVisible());
  await page.locator("#radarToggle").click();
  assert.ok(await page.locator("#radarStatus").isVisible());
  assert.ok(await page.locator("#imuStatus").isHidden());
  await page.locator("#radarToggle").click();
  const scan = page.locator("#lidarScan");
  await scan.waitFor();
  const miniScan = await scan.boundingBox();
  await page.getByRole("button", {name:"将雷达切到主画面"}).click();
  const mainScan = await scan.boundingBox();
  const miniCamera = await page.locator("#driveCamera").boundingBox();
  assert.ok(mainScan.width >= 840 && mainScan.height >= 385);
  assert.deepEqual(miniCamera, miniScan);
  assert.deepEqual(await page.locator("#swapView").boundingBox(), miniScan);
  await page.waitForFunction(() => {
    const image = document.querySelector("#driveCamera #view img");
    return image && getComputedStyle(image).objectFit === "contain";
  });
  await page.getByRole("button", {name:"将摄像头切到主画面"}).click();
  assert.deepEqual(await scan.boundingBox(), miniScan);
  assert.ok(await scan.evaluate(canvas => {
    const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
    for (let i = 0; i < pixels.length; i += 4) {
      if (pixels[i] === 137 && pixels[i + 1] === 255 && pixels[i + 2] === 205) return true;
    }
    return false;
  }), "live returns are painted on the mini scan");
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
  assert.equal(await page.getByRole("button", {name:"地图与巡检"}).count(), 0);
  await page.getByRole("button", {name:"地图", exact:true}).click();
  await page.getByRole("heading", {name:"地图", exact:true}).waitFor();
  assert.equal(await page.getByRole("button", {name:"自动探索建图"}).count(), 0);
  assert.ok(await page.getByRole("button", {name:"手动遥控建图"}).isVisible());
  assert.ok(await page.getByRole("heading", {name:"已保存地图"}).isVisible());
  for (const viewport of [{width:640,height:320}, {width:844,height:390}]) {
    await page.setViewportSize(viewport);
    const modes = await page.locator(".map-modes").boundingBox();
    const library = await page.locator(".map-library").boundingBox();
    assert.ok(library.x >= modes.x + modes.width && Math.abs(library.y - modes.y) < 2);
    assert.ok(library.y + library.height <= viewport.height);
    assert.ok(await page.locator("#mapsPage #driveDevice").isVisible());
  }
  await menu("设备");
  const devicePage = page.locator("#devicePage");
  await devicePage.getByRole("heading", {name:"设备", exact:true}).waitFor();
  const guard = devicePage.getByRole("switch", {name:"驾驶防碰撞"});
  assert.ok(await guard.isChecked());
  await guard.click();
  await page.waitForFunction(() => state.settings.collision_guard === false && !document.querySelector("#collisionGuard").checked);
  for (const viewport of [{width:640,height:320}, {width:844,height:390}]) {
    await page.setViewportSize(viewport);
    assert.deepEqual(await devicePage.boundingBox(), {x:0,y:0,...viewport});
    const connection = await page.locator(".device-connection").boundingBox();
    const settings = await page.locator(".device-preview").boundingBox();
    assert.ok(settings.x >= connection.x + connection.width);
    const lastSize = await devicePage.getByRole("button", {name:"2592 × 1944"}).boundingBox();
    assert.ok(lastSize.y + lastSize.height <= viewport.height);
  }
  await devicePage.getByRole("button", {name:"1280 × 720"}).click();
  await page.goBack();
  await page.getByRole("heading", {name:"地图",exact:true}).waitFor();
  await menu("设备");
  assert.equal(await guard.isChecked(), false);
  await guard.click();
  await page.waitForFunction(() => state.settings.collision_guard === true && document.querySelector("#collisionGuard").checked);
  assert.equal(await devicePage.getByRole("button", {name:"1280 × 720"}).getAttribute("aria-pressed"),"true");
  await devicePage.getByRole("button", {name:"640 × 360"}).click();
  await devicePage.getByRole("button", {name:"返回"}).click();
  await page.getByRole("heading", {name:"地图",exact:true}).waitFor();
  for (const destination of ["巡检", "记录", "地图", "驾驶"]) {
    await page.getByRole("button", {name:"展开菜单"}).click();
    await page.getByRole("dialog", {name:"菜单"}).getByRole("button", {name:destination, exact:true}).click();
    if (destination === "驾驶") await pad.waitFor();
    else await page.getByRole("heading", {name:destination === "记录" ? "巡检记录" : destination, exact:true}).waitFor();
  }
  assert.equal(packets.filter(p=>p.op==="down").length,downs);

  async function menu(destination) {
    await page.getByRole("button", {name:"展开菜单"}).click();
    await page.getByRole("dialog", {name:"菜单"}).getByRole("button", {name:destination, exact:true}).click();
  }
  await menu("地图");
  await page.getByRole("button", {name:"手动遥控建图"}).click({timeout:3000});
  await page.getByRole("img", {name:"实时地图"}).waitFor();
  await page.locator("#pad:enabled").waitFor();
  const mapPad = await pad.boundingBox();
  const mapCanvas = await page.locator("#mapCanvas").boundingBox();
  assert.deepEqual(mapCanvas, {x:0,y:0,...page.viewportSize()});
  assert.ok(await page.locator("#mappingPage .map-legend").isVisible());
  await page.waitForFunction(() => {
    const canvas = document.getElementById("mapCanvas");
    const {data} = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height);
    let free = false, softenedEdge = false;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i + 3] !== 255 || data[i] !== data[i+1] || data[i] !== data[i+2]) continue;
      const gray = data[i];
      if (gray === 240) free = true;
      // The input contains only 45, 166, and 240. Intermediate grays come from resampling.
      if (gray > 60 && gray < 150) softenedEdge = true;
      if (free && softenedEdge) return true;
    }
    return false;
  });
  async function assertMapFits() {
    await page.waitForFunction(() => {
      if (viewMode !== "fit" || !raster || !renderedImage) return false;
      const {x, y, scale} = mapFrame(), {left, top} = renderedImage;
      const mapX = mapCanvas.clientWidth/2 + (left-.5-x)*scale;
      const mapY = mapCanvas.clientHeight/2 + (y-top-.5)*scale;
      const minX = pad.hidden ? 0 : pad.getBoundingClientRect().right;
      const minY = Math.max($("mapTitle").parentElement.getBoundingClientRect().bottom,
        $("mapOverview").getBoundingClientRect().bottom);
      return mapX >= minX && mapY >= minY &&
        mapX + raster.width*scale <= mapCanvas.clientWidth &&
        mapY + raster.height*scale <= $("mapActions").parentElement.getBoundingClientRect().top;
    });
  }
  await assertMapFits();
  await page.getByRole("button", {name:"回到小车"}).click();
  await page.getByRole("button", {name:"全图",exact:true}).click();
  await assertMapFits();
  const initialScale = await page.evaluate(() => mapFrame().scale);
  const gridSpacing = () => page.evaluate(() => parseFloat($("mapScale").style.getPropertyValue("--interval")) /
    mapFrame().scale * renderedImage.cell_mm);
  const initialGrid = await gridSpacing();
  const touch = await page.context().newCDPSession(page);
  const contacts = (type, points) => touch.send("Input.dispatchTouchEvent", {type,touchPoints:points});
  await contacts("touchStart", [{x:370,y:150,id:1},{x:450,y:150,id:2}]);
  await contacts("touchMove", [{x:330,y:150,id:1},{x:490,y:150,id:2}]);
  await contacts("touchEnd", []);
  assert.ok(await page.evaluate(() => mapFrame().scale) > initialScale * 1.7);
  assert.ok(await gridSpacing() <= initialGrid);
  assert.ok(await page.locator("#mapScale").isVisible());
  const pannedFrom = await page.evaluate(() => mapFrame().x);
  await page.mouse.move(420,150);
  await page.mouse.down();
  await page.mouse.move(490,150);
  await page.mouse.up();
  assert.ok(await page.evaluate(() => mapFrame().x) < pannedFrom);
  assert.equal(packets.filter(p => p.op === "down").length, downs);
  await page.mouse.move(mapPad.x + mapPad.width/2, mapPad.y+10);
  await page.mouse.down();
  await control.waitForEvent("framereceived", {predicate:moving, timeout:2000});
  await control.waitForEvent("framesent", {timeout:2000, predicate:({payload}) => {
    const packet = JSON.parse(payload);
    const prior = packets.at(-2);
    return packet.op === "map_keep" && prior?.op === "hold" && prior.direction === "forward" &&
      prior.ticket === packet.ticket;
  }});
  await page.mouse.up();
  await menu("驾驶");
  await menu("地图");
  await page.getByRole("button", {name:"继续建图"}).click();
  await page.getByRole("button", {name:"结束建图"}).waitFor();
  await assertMapFits();
  await page.reload();
  await page.getByRole("button", {name:"设备",exact:true}).click();
  await page.locator("#saved button").first().click();
  await page.getByText("已连接",{exact:true}).waitFor();
  await page.getByRole("button",{name:"返回"}).click();
  await menu("地图");
  await page.getByText("控制连接中断",{exact:true}).waitFor();
  await page.getByRole("button", {name:"预览草稿"}).click();
  await page.locator("#continueMap").evaluate(button => {
    state.mapping.id = "obsolete-draft";
    button.click();
  });
  await page.locator("#mapReason").getByText("已暂停 · 请重新打开当前草稿",{exact:true}).waitFor();
  await page.locator("#continueMap").evaluate(button => {
    state.ticket -= 5;
    button.click();
  });
  await page.waitForFunction(() => state.mapping?.owner && state.mapping.phase === "running");
  await page.getByRole("button", {name:"结束建图"}).click();
  await page.getByRole("button", {name:"保存地图"}).click();
  await page.getByRole("textbox", {name:"地图名称"}).fill("客厅");
  await page.getByRole("button", {name:"确认保存"}).click();
  await page.getByRole("button", {name:"客厅", exact:true}).click();
  await page.getByRole("heading", {name:"客厅", exact:true}).waitFor();
  await assertMapFits();
  await page.getByRole("button", {name:"标点",exact:true}).click();
  const target = await page.evaluate(() => {
    const camera = mapFrame(), rect = mapCanvas.getBoundingClientRect();
    const [x, y] = renderedImage.pose;
    return [rect.left+rect.width/2+(Math.round(x)-camera.x)*camera.scale,
      rect.top+rect.height/2-(Math.round(y)-camera.y)*camera.scale];
  });
  await page.mouse.click(...target);
  await page.getByRole("textbox",{name:"点位名称"}).fill("客厅门口");
  await page.getByRole("button",{name:"保存点位"}).click();
  await page.waitForFunction(() => renderedImage?.points?.some(p => p.name === "客厅门口"));
  await page.mouse.click(...target);
  await page.getByRole("button",{name:"前往客厅门口"}).click();
  await page.waitForFunction(() => state.navigation?.phase === "arrived" && state.settled, null, {timeout:6000});
  await page.getByRole("button",{name:"从 Home 继续",exact:true}).click();
  await page.waitForFunction(() => state.mapping?.owner && !savedMap &&
    renderedImage?.points?.some(p => p.name === "客厅门口"));
  await page.getByRole("button",{name:"结束建图"}).click();
  await page.getByRole("button",{name:"不保存",exact:true}).click();
  await page.getByRole("button",{name:"确认丢弃"}).click();
  await page.waitForFunction(() => currentPage === "maps" && state.mapping.phase === "idle");
  await page.getByRole("button", {name:"手动遥控建图"}).click();
  await page.getByRole("button", {name:"结束建图"}).click();
  await page.getByRole("button", {name:"保存地图"}).click();
  await page.getByRole("textbox", {name:"地图名称"}).fill("二楼");
  await page.getByRole("button", {name:"确认保存"}).click();
  await page.getByRole("button", {name:"二楼", exact:true}).waitFor();
  await page.reload();
  await menu("设备");
  await page.locator("#saved button").first().click();
  await page.getByText("已连接",{exact:true}).waitFor();
  await page.getByRole("button",{name:"返回"}).click();
  await menu("地图");
  for (const name of ["客厅","二楼"]) {
    await page.getByRole("button", {name, exact:true}).click();
    await page.getByRole("heading", {name, exact:true}).waitFor();
    await menu("地图");
  }
  await page.getByRole("button", {name:"手动遥控建图"}).click();
  await page.getByRole("heading", {name:"手动遥控建图"}).waitFor();
  await pad.waitFor();
  assert.equal(await page.getByRole("combobox", {name:"建图限速"}).count(), 0);
  assert.equal(await page.evaluate(() => {
    const reason = $("mapReason"), original = reason.textContent;
    reason.textContent = "";
    const initial = mapFrame();
    reason.textContent = "已停车，等待车轮里程计数据";
    const waiting = mapFrame();
    reason.textContent = original;
    return initial.scale === waiting.scale && initial.y === waiting.y && initial.x === waiting.x;
  }), true);
  assert.equal(await page.evaluate(() => state.settled), true);
  await menu("驾驶");
  await menu("地图");
  await page.getByRole("button", {name:"继续建图"}).click();
  await page.getByRole("button", {name:"结束建图"}).click();
  await page.getByRole("button", {name:"继续建图"}).waitFor();
  await page.getByRole("button", {name:"保存地图"}).click();
  await page.getByRole("textbox", {name:"地图名称"}).fill("走廊");
  await page.getByRole("button", {name:"确认保存"}).click();
  await page.getByRole("button", {name:"走廊", exact:true}).waitFor();

  await page.getByRole("button", {name:"手动遥控建图"}).click();
  await page.getByRole("button", {name:"结束建图"}).click();
  for (const choice of ["取消", "确认丢弃"]) {
    await page.getByRole("button", {name:"不保存", exact:true}).click();
    await page.getByRole("dialog", {name:"丢弃本次建图草稿？"}).getByRole("button", {name:choice}).click();
  }
  await page.waitForFunction(() => currentPage === "maps" && state.mapping.phase === "idle");
  assert.equal(await page.locator("#mapList .map-row").count(), 3);
  assert.ok(await page.getByRole("button", {name:"手动遥控建图"}).isEnabled());
  await page.getByRole("button", {name:"客厅的更多操作"}).click({timeout:3000});
  await page.getByRole("button", {name:"重命名", exact:true}).click();
  await page.getByRole("textbox", {name:"地图名称"}).fill("一楼");
  await page.getByRole("button", {name:"确认保存"}).click();
  await page.getByRole("button", {name:"一楼", exact:true}).click();
  await page.getByRole("heading", {name:"一楼", exact:true}).waitFor();
  await menu("地图");
  for (const choice of ["取消", "确认删除"]) {
    await page.getByRole("button", {name:"一楼的更多操作"}).click();
    await page.getByRole("button", {name:"删除", exact:true}).click();
    const confirm = page.getByRole("dialog", {name:"删除「一楼」？"});
    await confirm.getByRole("button", {name:choice, exact:true}).click();
    if (choice === "取消") {
      await page.getByRole("button", {name:"一楼", exact:true}).click();
      await page.getByRole("heading", {name:"一楼", exact:true}).waitFor();
      await menu("地图");
    }
  }
  await page.getByRole("button", {name:"一楼",exact:true}).waitFor({state:"hidden"});
  await page.getByRole("button", {name:"走廊",exact:true}).click();
  await page.getByRole("heading", {name:"走廊", exact:true}).waitFor();
  // Use a real canvas click, the production WebSocket and the simulated differential drive.
  await page.waitForFunction(() => savedMap?.image === renderedImage && !!raster);
  await page.waitForFunction(() => state.map_position?.id === savedMap.id && state.map_position.pose &&
    !state.drive_busy && !state.navigation.active);
  const goTarget = await page.evaluate(() => {
    const [x,y,yaw] = renderedImage.pose, gridX = Math.round(x+8*Math.cos(yaw)), gridY = Math.round(y+8*Math.sin(yaw));
    const rect = mapCanvas.getBoundingClientRect(), frame = mapFrame();
    return {x:gridX,y:gridY,px:rect.left+rect.width/2+(gridX-frame.x)*frame.scale,
      py:rect.top+rect.height/2-(gridY-frame.y)*frame.scale};
  });
  await page.mouse.click(goTarget.px,goTarget.py);
  await page.getByRole("button",{name:"前往此处"}).click();
  await page.waitForFunction(() => state.navigation?.active && !state.settled);
  await page.waitForFunction(() => state.navigation?.phase === "arrived" && state.settled, null, {timeout:10000});
  const nav = await page.evaluate(() => state.navigation);
  assert.deepEqual(nav.target,[goTarget.x,goTarget.y]);
  assert.ok(Math.hypot(nav.pose[0]-goTarget.x,nav.pose[1]-goTarget.y) <= 1.6);
  const legacy = await browser.newPage({viewport:{width:792,height:363}});
  await legacy.routeWebSocket("**/control", socket => {
    const server = socket.connectToServer();
    server.onMessage(message => {
      const status = JSON.parse(message.toString());
      delete status.mapping;
      delete status.settings.collision_guard;
      socket.send(JSON.stringify(status));
    });
  });
  await connect(legacy, false);
  await legacy.getByText("请更新树莓派服务以启用防碰撞驾驶",{exact:true}).waitFor();
  assert.ok(await legacy.getByRole("button", {name:"前进", exact:true}).isDisabled());
  await legacy.locator("#exitDrive").click();
  await legacy.locator('#menu [data-target="maps"]').click();
  await legacy.locator("#mapsPage").getByText("当前车端服务未提供建图，请更新树莓派服务").waitFor();
  assert.ok(await legacy.getByRole("button", {name:"手动遥控建图"}).isDisabled());
  assert.ok(await legacy.getByText("控制连接已断开", {exact:true}).count() === 0);
  await legacy.close();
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
