// SPDX-License-Identifier: Apache-2.0
"use strict";
const $ = id => document.getElementById(id);
const buttons = [...document.querySelectorAll("[data-dir]")];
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

function fresh() {
  return state && performance.now() - lastStatus < 300;
}

function render() {
  const blocked = $("livePage").hidden || !!document.querySelector("dialog[open]") || !fresh() || !state.online || !landscape.matches || document.hidden;
  if (blocked) release();
  for (const button of buttons)
    button.disabled = blocked || (state.drive_busy && !held) || (!!held && held !== button.dataset.dir);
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
  if (preview) preview.abort();
  preview = null;
  $("view").replaceChildren();
}

async function startPreview() {
  stopPreview();
  const run = new AbortController();
  preview = run;
  $("cameraState").textContent = "连接中…";
  const frameIntervalMs = 100;
  while (!run.signal.aborted) {
    const started = performance.now();
    const frame = new Image();
    if (state?.pilot_camera) frame.crossOrigin = "anonymous";
    frame.alt = "Raspberry Pi camera";
    let timeout;
    const cancel = () => frame.removeAttribute("src");
    run.signal.addEventListener("abort", cancel, {once:true});
    try {
      frame.src = base + "/frame.jpg?width=640&t=" + Date.now();
      timeout = setTimeout(cancel, 6000);
      await frame.decode();
      if (run.signal.aborted) return;
      frame.dataset.at = performance.now();
      $("view").replaceChildren(frame);
      $("cameraState").textContent = "实时";
    } catch {
      if (run.signal.aborted) return;
      $("view").replaceChildren();
      $("cameraState").textContent = "暂无画面";
    } finally {
      clearTimeout(timeout);
      run.signal.removeEventListener("abort", cancel);
    }
    const delay = frame.naturalWidth ? Math.max(0, frameIntervalMs - (performance.now() - started)) : 1000;
    await new Promise(resolve => setTimeout(resolve, delay));
  }
}

function disconnect(message = "") {
  clearTimeout(opening);
  release();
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
      localStorage.setItem("pilot.host", host);
      $("device").textContent = next.demo ? "演示设备" : "设备在线";
      $("deviceSheet").close();
      $("connectStatus").textContent = host;
    }
    state = next;
    if (first) {
      if ($("reportsPage").hidden) startPreview();
      patrolRender();
    }
    lastStatus = performance.now();
    $("message").textContent = next.notice || "";
    if (next.notice && held) release();
    render();
  };
};
$("disconnect").onclick = () => disconnect();
for (const button of buttons) {
  button.oncontextmenu = event => event.preventDefault();
  button.onpointerdown = event => {
    if ($("livePage").hidden || button.disabled || held || !event.isPrimary || event.button !== 0 || !fresh() || !landscape.matches) return;
    held = button.dataset.dir;
    pointer = event.pointerId;
    button.setPointerCapture(pointer);
    send("down", held);
    render();
  };
  button.onpointermove = event => {
    if (event.pointerId === pointer && !button.contains(document.elementFromPoint(event.clientX,event.clientY))) release();
  };
  button.onpointerup = button.onpointercancel = button.onlostpointercapture = event => {
    if (event.pointerId === pointer) release();
  };
}
setInterval(() => {
  if (!state) return;
  if (performance.now() - lastStatus > 3000) return disconnect("设备连接超时。");
  render();
  if (held && !socket.bufferedAmount) send("hold", held);
}, 100);
window.addEventListener("blur", release);
window.addEventListener("pagehide", () => disconnect());
document.addEventListener("visibilitychange", () => { if (document.hidden) disconnect(); });
landscape.addEventListener("change", render);
