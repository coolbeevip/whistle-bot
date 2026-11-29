// SPDX-License-Identifier: Apache-2.0
"use strict";
const $ = id => document.getElementById(id);
let suspendedPointer = null;
let requested = false, owned = false, frameUntil = 0, frameTimer;
const landscape = matchMedia("(orientation: landscape)");
let socket, base, state, lastStatus, held, pointer, opening, preview;
$("host").value = localStorage.getItem("pilot.host") || "";

function send(op, direction) {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({op, direction, browser_ms:Date.now(), ticket:state?.ticket}));
  }
}

function release() {
  if (held) send("up", held);
  held = pointer = null;
}

function leaveDriving() {
  suspendedPointer = null;
  release();
  if (requested || owned) send("pilot_leave");
  requested = owned = false;
  render();
}

function inputReady() {
  return owned && fresh() && state.online && performance.now() < frameUntil &&
    landscape.matches && !document.hidden && !$("livePage").hidden && !document.querySelector("dialog[open]");
}

function fresh() {
  return state && performance.now() - lastStatus < 300;
}

function render() {
  if (!inputReady()) {
    if (owned && pointer != null) suspendedPointer = pointer;
    release();
  }
  $("pad").hidden = !owned;
  $("pad").disabled = !inputReady();
  $("pad").dataset.direction = held || "";
  $("claim").hidden = !state;
  $("claim").textContent = owned ? "退出驾驶" : requested ? "申请中…" : "驾驶";
  $("claim").disabled = !owned && (requested || typeof state?.pilot_owner !== "boolean" || !fresh() || !state?.online || state.drive_busy || performance.now() >= frameUntil);
  $("connectCenter").hidden = !!state;
  $("frameWarning").hidden = !owned || performance.now() < frameUntil;
  $("rotate").hidden = landscape.matches;
  if (!state) return;
  $("chassis").textContent = !fresh() ? "信号延迟" : !state.online ? "离线" :
    state.drive_busy ? (held ? "行驶中" : "占用中") : "就绪";
  const lidar = state.lidar;
  $("lidarState").textContent = lidar?.status === "live" && fresh() ? "实时" :
    lidar?.status === "stale" || lidar?.status === "live" ? "数据过期" : "未连接";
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

function stopPreview() {
  clearTimeout(frameTimer);
  frameUntil = 0;
  if (preview) preview.abort();
  preview = null;
  $("view").replaceChildren();
}

async function startPreview() {
  stopPreview();
  const run = new AbortController();
  preview = run;
  $("cameraState").textContent = "连接中…";
  let lastNumber = null;
  while (!run.signal.aborted) {
    const request = new AbortController();
    const cancel = () => request.abort();
    run.signal.addEventListener("abort", cancel, {once:true});
    const timeout = setTimeout(cancel, 3000);
    let url;
    try {
      const response = await fetch(base + "/frame.jpg?width=640&after=" + (lastNumber ?? -1),
        {cache:"no-store", signal:request.signal});
      const number = response.headers.get("X-Frame");
      if (!response.ok || !number || !/^\d+$/.test(number)) throw Error("frame");
      if (number !== lastNumber) {
        url = URL.createObjectURL(await response.blob());
        const frame = new Image();
        frame.src = url;
        frame.alt = "实时画面";
        await frame.decode();
        if (run.signal.aborted) return;
        $("view").replaceChildren(frame);
        lastNumber = number;
        frame.dataset.at = performance.now();
        frameUntil = Number(frame.dataset.at) + 500;
        clearTimeout(frameTimer);
        frameTimer = setTimeout(render, 500);
        $("cameraState").textContent = "实时";
        render();
      }
    } catch {
      if (run.signal.aborted) return;
      $("cameraState").textContent = "等待画面";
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
  socket = state = null;
  if (old) old.close();
  stopPreview();
  $("setup").hidden = false;
  $("disconnect").hidden = true;
  $("device").textContent = "连接设备";
  $("chassis").textContent = "离线";
  $("cameraState").textContent = $("lidarState").textContent = "未连接";
  $("sectors").hidden = true;
  $("connectStatus").textContent = message;
  $("connectCenter").textContent = message ? "重新连接" : "连接设备";
  patrolRender(); render();
  $("message").textContent = message;
}

$("setup").onsubmit = event => {
  event.preventDefault();
  const host = $("host").value.trim();
  if (!/^[a-z0-9.-]+(:[0-9]{1,5})?$/i.test(host)) {
    $("message").textContent = "请输入主机名或 IPv4 地址，可附端口。";
    return;
  }
  disconnect();
  let ws;
  try {
    base = new URL("http://" + host + (host.includes(":") ? "" : ":8080")).origin;
    ws = new WebSocket(base.replace(/^http:/,"ws:") + "/control");
  } catch { disconnect("地址无效。"); return; }
  socket = ws;
  $("setup").hidden = true;
  $("disconnect").hidden = false;
  $("connectStatus").textContent = "连接中…";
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
      $("device").textContent = next.demo ? "演示设备" : "设备在线";
      $("deviceSheet").close();
      $("connectStatus").textContent = host;
    }
    if (owned && !next.pilot_owner) requested = false;
    if (next.notice && !next.pilot_owner) requested = false;
    owned = requested && next.pilot_owner === true;
    state = next;
    if (first) {
      if ($("reportsPage").hidden) startPreview();
      patrolRender();
    }
    lastStatus = performance.now();
    $("message").textContent = typeof next.pilot_owner === "boolean" ? next.notice || "" : "请更新树莓派服务以启用驾驶";
    if (next.notice && held) release();
    render();
  };
};
$("disconnect").onclick = () => disconnect();
$("claim").onclick = () => {
  if (owned) return leaveDriving();
  requested = true;
  send("pilot_claim");
  render();
};
const pad = $("pad");
function steer(event) {
  if (!inputReady()) return;
  const box = pad.getBoundingClientRect();
  const x = (event.clientX - box.left) / box.width - .5;
  const y = (event.clientY - box.top) / box.height - .5;
  if (suspendedPointer === event.pointerId && event.buttons === 1 && Math.hypot(x,y) <= .12) {
    pointer = suspendedPointer;
    suspendedPointer = null;
  }
  if (pointer !== event.pointerId) return;
  let direction = null;
  if (Math.hypot(x,y) > .12) {
    const horizontal = Math.abs(x) > Math.abs(y);
    direction = horizontal ? (x > 0 ? "right" : "left") : (y > 0 ? "reverse" : "forward");
    const adjacent = [x > 0 ? "right" : "left", y > 0 ? "reverse" : "forward"];
    if (adjacent.includes(held) && Math.abs(Math.abs(x)-Math.abs(y)) < .065) direction = held;
  }
  if (held === direction) return;
  if (held) send("up", held);
  held = direction;
  if (held) send("down", held);
  pad.dataset.direction = held || "";
}
pad.onpointerdown = event => {
  if (!inputReady() || !event.isPrimary || event.button !== 0) return;
  suspendedPointer = null;
  pointer = event.pointerId;
  pad.setPointerCapture(pointer);
  steer(event);
};
pad.onpointermove = steer;
pad.onpointerup = pad.onpointercancel = pad.onlostpointercapture = event => {
  if (event.pointerId === pointer) { release(); render(); }
};
setInterval(() => {
  if (!state) return;
  if (performance.now() - lastStatus > 3000) return disconnect("设备连接超时。");
  render();
  if (owned && fresh() && !socket.bufferedAmount) {
    if (held) send("hold", held);
    send("pilot_keep");
  }
}, 100);
window.addEventListener("blur", leaveDriving);
window.addEventListener("pagehide", () => disconnect());
document.addEventListener("visibilitychange", () => { if (document.hidden) disconnect(); });
landscape.addEventListener("change", render);
