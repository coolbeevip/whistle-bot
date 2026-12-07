// SPDX-License-Identifier: Apache-2.0
"use strict";
const $ = id => document.getElementById(id);
let previewJpeg, savingPhoto = false, photoTimer;
let nextClaimAt = 0, focused = true;
let requested = false, owned = false, frameUntil = 0, frameTimer;
const landscape = matchMedia("(orientation: landscape)");
let socket, base, state, lastStatus, held, pointer, opening, preview;
$("host").value = localStorage.getItem("pilot.host") || "";

const gearPad = $("gears");
let selectedGear = "gear1";
function selectGear(button) {
  if (gearPad.disabled) return;
  selectedGear = button.value;
  for (const key of gearPad.children) key.setAttribute("aria-pressed", String(key === button));
}
for (const button of gearPad.children) {
  button.onclick = () => selectGear(button);
  button.onpointerup = event => {
    if (!event.isPrimary && event.pointerType === "touch" &&
        document.elementFromPoint(event.clientX, event.clientY) === button) selectGear(button);
  };
}

function send(op, direction, fields) {
  if (socket?.readyState === WebSocket.OPEN) {
    const packet = {op, direction, browser_ms:Date.now(), ticket:state?.ticket, ...fields};
    if (op === "down" && state?.pilot_gears) packet.gear = selectedGear;
    socket.send(JSON.stringify(packet));
  }
}

function supportsCollisionGuard() {
  return typeof state?.settings?.collision_guard === "boolean";
}

const collisionGuard = $("collisionGuard");
collisionGuard.onclick = event => {
  event.preventDefault(); // Display the setting confirmed by the rover.
  send("chassis_setting", undefined, {key:"collision_guard", value:!state.settings.collision_guard});
};

function release() {
  if (held) send("up", held);
  held = pointer = null;
}

function leaveDriving() {
  release();
  if (requested || owned) send("pilot_leave");
  requested = owned = false;
  render();
}

function inputReady() {
  return fresh() && state.online && ((owned && !livePage.hidden && supportsCollisionGuard()) || (manualMapDriving() && !state.mapping.reason)) &&
    landscape.matches && !document.hidden && !document.querySelector("dialog[open]");
}

function fresh() {
  return state && performance.now() - lastStatus < 300;
}

let drawnRanges, drawnDetailScale, preferRadar = false;
const livePage = $("livePage");
const swapView = $("swapView");
swapView.onclick = () => {
  preferRadar = !preferRadar;
  render();
};
function renderScan(ranges) {
  const canvas = $("lidarScan");
  canvas.hidden = !Array.isArray(ranges) || ranges.length !== 180;
  swapView.hidden = canvas.hidden;
  if (state?.lidar?.status !== "live") preferRadar = false;
  const radarMain = preferRadar && !canvas.hidden;
  livePage.classList.toggle("radar-main", radarMain);
  if (canvas.hidden) return;
  swapView.setAttribute("aria-label", radarMain ? "将摄像头切到主画面" : "将雷达切到主画面");
  const hint = radarMain && performance.now() >= frameUntil ? "摄像头暂无画面" : "";
  if (swapView.textContent !== hint) swapView.textContent = hint;

  const size = radarMain ? Math.max(320, Math.round(Math.min(innerWidth, innerHeight) * devicePixelRatio)) : 320;
  if (livePage.hidden) return;
  // The camera thumbnail has the same content width as the small radar canvas.
  const detailScale = radarMain ? $("driveCamera").clientWidth / Math.min(canvas.clientWidth, canvas.clientHeight) : 1;
  if (drawnRanges === ranges && canvas.width === size && drawnDetailScale === detailScale) return;
  drawnDetailScale = detailScale;
  if (canvas.width !== size) canvas.width = canvas.height = size;
  drawnRanges = ranges;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(size / 160, 0, 0, size / 160, 0, 0);
  ctx.clearRect(0, 0, 160, 160);
  const center = 80, radius = 65;
  // The inner half spans 0–1 m; the outer half spans 1–8 m.
  const rangeRadius = mm => radius / 2 * (mm <= 1000 ? mm / 1000 : 1 + (mm - 1000) / 7000);
  const intermediateMeters = [2, 4, 6];
  if (radarMain) {
    ctx.strokeStyle = "#374f5a";
    ctx.lineWidth = 0.4;
    for (const meters of intermediateMeters) {
      ctx.beginPath();
      ctx.arc(center, center, rangeRadius(meters * 1000), 0, Math.PI * 2);
      ctx.stroke();
    }
  }
  ctx.strokeStyle = "#53727d";
  ctx.lineWidth = 0.7;
  for (const r of [radius / 2, radius]) {
    ctx.beginPath();
    ctx.arc(center, center, r, 0, Math.PI * 2);
    ctx.stroke();
  }
  ctx.beginPath();
  ctx.moveTo(center - radius, center);
  ctx.lineTo(center + radius, center);
  ctx.moveTo(center, center - radius);
  ctx.lineTo(center, center + radius);
  ctx.stroke();
  ctx.fillStyle = "#89ffcd";
  const dotRadius = detailScale;
  ctx.beginPath();
  ranges.forEach((mm, index) => {
    if (!Number.isFinite(mm) || mm < 100 || mm > 8000) return;
    const r = rangeRadius(mm);
    const angle = index * Math.PI / 90;
    const x = center + r * Math.sin(angle), y = center - r * Math.cos(angle);
    ctx.moveTo(x + dotRadius, y);
    ctx.arc(x, y, dotRadius, 0, Math.PI * 2);
  });
  ctx.fill();
  ctx.fillStyle = "#fff";
  ctx.beginPath();
  ctx.moveTo(center, center - 5);
  ctx.lineTo(center + 3, center + 3);
  ctx.lineTo(center - 3, center + 3);
  ctx.fill();
  ctx.fillStyle = "#d3e4ea";
  ctx.font = `${11 * detailScale}px sans-serif`;
  ctx.textAlign = "right";
  ctx.fillText("1m", center + radius / 2 - 5 * detailScale, center - 4 * detailScale);
  ctx.fillText("8m", center + radius - 5 * detailScale, center - 4 * detailScale);
  if (radarMain) {
    ctx.fillStyle = "#bccfd7";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    for (const meters of intermediateMeters) {
      ctx.fillText(meters + "m", center + 2 * detailScale, center - rangeRadius(meters * 1000) + 2 * detailScale);
    }
    ctx.textBaseline = "alphabetic";
  }
}

function render() {
  collisionGuard.checked = state?.settings?.collision_guard ?? true;
  collisionGuard.disabled = !fresh() || !supportsCollisionGuard();
  const hint = !state ? "连接设备后可设置" : !supportsCollisionGuard() ? "请更新树莓派服务以启用防碰撞" :
    collisionGuard.checked ? "遇障或雷达缺测时停车" : "已关闭，由驾驶者判断距离";
  if ($("guardHint").textContent !== hint) $("guardHint").textContent = hint;
  if (!inputReady()) {
    release();
  }
  $("shutter").disabled = savingPhoto || !previewJpeg || performance.now() >= frameUntil;
  $("pad").disabled = !inputReady();
  gearPad.disabled = !inputReady() || !state?.pilot_gears;
  gearPad.hidden = !!state && !state.pilot_gears;
  for (const key of $("pad").children) key.classList.toggle("is-held", key.dataset.direction === held);
  $("connectCenter").hidden = !!state;
  $("frameWarning").hidden = !owned || performance.now() < frameUntil;
  $("rotate").hidden = landscape.matches;
  const percent = fresh() && state.online ? state.battery_percent : null;
  const validBattery = Number.isInteger(percent) && percent >= 0 && percent <= 100;
  $("batteryFill").setAttribute("width", validBattery ? 14 * percent / 100 : 0);
  $("roverBattery").dataset.known = String(validBattery);
  $("roverBattery").setAttribute("aria-label", validBattery ? "小车电量 " + percent + "%" : "小车电量未知");
  const chassis = !state?.online ? "离线" : !fresh() ? "信号延迟" :
    state.drive_busy ? (held ? "行驶中" : "占用中") : "就绪";
  const lidar = state?.lidar;
  const radarConnected = lidar?.status === "live" && fresh();
  renderScan(radarConnected ? lidar.ranges_mm : null);
  const radar = radarConnected ? "实时" :
    lidar?.status === "stale" || lidar?.status === "live" ? "数据过期" : "未连接";
  $("driveDevice").dataset.tone = !state ? "unknown" : !fresh() ? "warning" : state.online ? "ok" : "error";
  $("driveDevice").setAttribute("aria-label","BASE 底盘" + chassis + "，设备连接");
  $("radarToggle").dataset.tone = !state ? "unknown" : radarConnected ? "ok" : !fresh() || lidar?.status === "stale" ? "warning" : "error";
  $("radarToggle").setAttribute("aria-label","LiDAR 雷达" + radar + "，查看详情");
  $("radarStatus").textContent = "雷达" + radar;
  const imu = state?.imu;
  const imuState = !state || !imu ? "unknown" : fresh() ? imu.status : "stale";
  const imuLabel = {ready:"航向就绪", calibrating:"等待校准", stale:"数据过期", unavailable:"无数据"}[imuState] || "状态未知";
  $("imuToggle").dataset.tone = {ready:"ok", calibrating:"warning", stale:"warning", unavailable:"error"}[imuState] || "unknown";
  $("imuToggle").setAttribute("aria-label", "IMU " + imuLabel + "，查看详情");
  $("imuStatus").textContent = "IMU " + imuLabel;
  $("imuAxes").hidden = !["ready","calibrating"].includes(imuState) || !imu?.accel_g || !imu?.gyro_dps;
  if (!$("imuAxes").hidden && $("imuDetails").open) {
    $("imuAccel").textContent = imu.accel_g.map(v => v.toFixed(2)).join(" / ");
    $("imuGyro").textContent = imu.gyro_dps.map(v => v.toFixed(2)).join(" / ");
  }
  $("sectors").hidden = !fresh() || lidar?.status !== "live";
  if (!$("sectors").hidden) {
    for (const id of ["front","right","rear","left"]) {
      const value = lidar.sectors_mm?.[id];
      $(id).textContent = Number.isFinite(value) ? value + " mm" : "—";
    }
  }
}

for (const sector of ["front","right","rear","left"]) {
  const name = document.createElement("dt"), value = document.createElement("dd");
  name.textContent = ({front:"前方",right:"右侧",rear:"后方",left:"左侧"})[sector];
  value.id = sector;
  $("sectors").append(name, value);
}

const sizes = Array.from($("resolutions").querySelectorAll("button"));
const savedWidth = localStorage.getItem("pilot.previewWidth");
let previewWidth = sizes.some(button => button.value === savedWidth) ? savedWidth : "640";

for (const button of sizes) {
  button.setAttribute("aria-pressed", String(button.value === previewWidth));
  button.onclick = () => {
    previewWidth = button.value;
    localStorage.setItem("pilot.previewWidth", previewWidth);
    for (const size of sizes) size.setAttribute("aria-pressed", String(size === button));
  };
}

async function takePhoto() {
  const jpeg = previewJpeg;
  if (savingPhoto || !jpeg || performance.now() >= frameUntil) return;
  savingPhoto = true;
  const shutter = $("shutter");
  shutter.disabled = true;
  clearTimeout(photoTimer);
  shutter.classList.remove("saved");
  $("photoStatus").textContent = "";
  try {
    const gallery = window.Capacitor?.Plugins?.PilotPhotos;
    if (gallery) {
      const reader = new FileReader();
      const data = await new Promise((resolve, reject) => {
        reader.onload = () => resolve(reader.result.split(",")[1]);
        reader.onerror = reject;
        reader.readAsDataURL(jpeg);
      });
      await gallery.save({data, allowPrompt: !held});
    } else {
      const link = document.createElement("a");
      link.href = URL.createObjectURL(jpeg);
      link.download = "Whistle-" + Date.now() + ".jpg";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }
    shutter.classList.add("saved");
    shutter.setAttribute("aria-label", "照片已保存");
  } catch (error) {
    $("photoStatus").textContent = error.message || "照片保存失败";
  } finally {
    savingPhoto = false;
    render();
    photoTimer = setTimeout(() => {
      shutter.classList.remove("saved");
      shutter.setAttribute("aria-label", "拍照");
      $("photoStatus").textContent = "";
    }, 1800);
  }
}

$("shutter").onpointerup = event => {
  if (event.button === 0 && document.elementFromPoint(event.clientX, event.clientY) === $("shutter")) takePhoto();
};
$("shutter").onclick = event => { if (event.detail === 0) takePhoto(); };

function stopPreview() {
  clearTimeout(frameTimer);
  frameUntil = 0;
  previewJpeg = null;
  $("shutter").disabled = true;
  if (preview) preview.abort();
  preview = null;
  $("view").replaceChildren();
  $("cameraState").textContent = "";
}

async function startPreview() {
  stopPreview();
  const run = new AbortController();
  preview = run;
  let lastNumber = null;
  while (!run.signal.aborted) {
    const request = new AbortController();
    const cancel = () => request.abort();
    run.signal.addEventListener("abort", cancel, {once:true});
    const timeout = setTimeout(cancel, 3000);
    let url;
    try {
      const response = await fetch(base + "/frame.jpg?width=" + previewWidth + "&after=" + (lastNumber ?? -1),
        {cache:"no-store", signal:request.signal});
      const number = response.headers.get("X-Frame");
      if (!response.ok || !number || !/^\d+$/.test(number)) throw Error("frame");
      if (number !== lastNumber) {
        const jpeg = await response.blob();
        url = URL.createObjectURL(jpeg);
        const frame = new Image();
        frame.src = url;
        frame.alt = "实时画面";
        await frame.decode();
        if (run.signal.aborted) return;
        $("view").replaceChildren(frame);
        previewJpeg = jpeg;
        lastNumber = number;
        frame.dataset.at = performance.now();
        frameUntil = Number(frame.dataset.at) + 500;
        clearTimeout(frameTimer);
        frameTimer = setTimeout(render, 500);
        $("cameraState").textContent = `${frame.naturalWidth} × ${frame.naturalHeight}`;
        render();
      }
    } catch {
      if (run.signal.aborted) return;
    } finally {
      clearTimeout(timeout);
      if (url) URL.revokeObjectURL(url);
      run.signal.removeEventListener("abort", cancel);
    }
    await new Promise(resolve => setTimeout(resolve, 60));
  }
}

function disconnect(message = "") {
  clearTimeout(opening);
  leaveDriving();
  const old = socket;
  const wasConnected = !!state;
  socket = state = null;
  clearMapConnection(wasConnected);
  selectedGear = "gear1";
  for (const key of gearPad.children) key.setAttribute("aria-pressed", String(key.value === selectedGear));
  nextClaimAt = 0;
  if (old) old.close();
  stopPreview();
  updateDeviceConnection();
  $("device").hidden = false;
  $("sectors").hidden = true;
  $("connectStatus").textContent = message;
  render();
  $("message").textContent = message;
}

$("setup").onsubmit = event => {
  event.preventDefault();
  const host = $("host").value.trim();
  if (!/^[a-z0-9.-]+(:[0-9]{1,5})?$/i.test(host)) {
    $("connectStatus").textContent = "请输入主机名或 IPv4 地址，可附端口。";
    return;
  }
  disconnect();
  let ws;
  try {
    base = new URL("http://" + host + (host.includes(":") ? "" : ":8080")).origin;
    ws = new WebSocket(base.replace(/^http:/,"ws:") + "/control");
  } catch { disconnect("地址无效。"); return; }
  socket = ws;
  updateDeviceConnection();
  $("connectStatus").textContent = host;
  opening = setTimeout(() => disconnect("树莓派未响应。"), 6000);
  ws.onclose = () => { if (socket === ws) disconnect("连接已断开，请重新连接。"); };
  ws.onmessage = event => {
    if (socket !== ws) return;
    let next;
    try { next = JSON.parse(event.data); } catch { return; }
    if (!Number.isFinite(next?.ticket) || typeof next.online !== "boolean") return;
    const first = !state;
    if (first) {
      clearTimeout(opening);
      saveHost(host);
      $("device").hidden = true;
      $("connectStatus").textContent = host;
    }
    if (owned && !next.pilot_owner) requested = false;
    if (next.notice && !next.pilot_owner) requested = false;
    owned = requested && next.pilot_owner === true;
    state = next;
    if (next.navigation?.owner && currentPage === "mapping" && savedMap?.id === next.navigation.id &&
        focused && !document.hidden && !document.querySelector("dialog[open]") && !ws.bufferedAmount) {
      mapCommand("map_nav_keep", {id:savedMap.id});
    }
    // Renew the held key first, before the map heartbeat queues data or a redraw delays timers.
    if (next.mapping?.owner && mapViewStarted && !document.hidden && !ws.bufferedAmount) {
      if (held && manualMapDriving() && !next.mapping.reason && !next.notice) send("hold", held);
      mapCommand("map_keep");
    }
    if (first) updateDeviceConnection();
    if (first && !livePage.hidden) startPreview();
    if (first && (!$("mapsPage").hidden || !$("mappingPage").hidden)) subscribeToMap(true);
    receiveMap(next);
    lastStatus = performance.now();
    if (!owned && supportsCollisionGuard() && focused && !document.hidden && landscape.matches && !$("livePage").hidden &&
        !document.querySelector("dialog[open]") && next.pilot_owner === false &&
        next.online && next.settled && !next.drive_busy && lastStatus >= nextClaimAt) {
      requested = true;
      nextClaimAt = lastStatus + 1200;
      send("pilot_claim");
    }
    $("message").textContent = !livePage.hidden && !supportsCollisionGuard() ? "请更新树莓派服务以启用防碰撞驾驶" :
      typeof next.pilot_owner === "boolean" ? next.notice || "" : "请更新树莓派服务以启用驾驶";
    if (next.notice && held) release();
    render();
  };
};
$("disconnect").onclick = () => disconnect();
const pad = $("pad");
pad.onpointerdown = event => {
  const key = event.target.closest("button[data-direction]");
  if (!key || !inputReady() || pointer != null || !event.isPrimary || event.button !== 0) return;
  pointer = event.pointerId;
  key.setPointerCapture(pointer);
  held = key.dataset.direction;
  send("down", held);
  render();
};
pad.onpointermove = event => {
  if (event.pointerId !== pointer) return;
  const key = document.elementFromPoint(event.clientX, event.clientY);
  if (key?.closest("#pad button")?.dataset.direction !== held) {
    release();
    render();
  }
};
pad.onpointerup = pad.onpointercancel = pad.onlostpointercapture = event => {
  if (event.pointerId === pointer) { release(); render(); }
};
setInterval(() => {
  if (!state) return;
  if (performance.now() - lastStatus > 3000) return disconnect("设备连接超时。");
  render();
  if (state.mapping?.owner && held && manualMapDriving() && fresh() && !socket.bufferedAmount && !document.hidden) {
    send("hold", held);
  }
  if (owned && fresh() && !socket.bufferedAmount) {
    if (held) send("hold", held);
    send("pilot_keep");
  }
}, 100);
window.addEventListener("blur", () => { focused = false; stopNavigation(); leaveDriving(); });
window.addEventListener("focus", () => { focused = true; });
window.addEventListener("pagehide", () => disconnect());
document.addEventListener("visibilitychange", () => { if (document.hidden) disconnect(); });
landscape.addEventListener("change", render);
