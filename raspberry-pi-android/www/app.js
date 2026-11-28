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
  const blocked = !fresh() || !state.online || landscape.matches || document.hidden;
  if (blocked) release();
  for (const button of buttons)
    button.disabled = blocked || (state.drive_busy && !held) || (!!held && held !== button.dataset.dir);
  $("rotate").hidden = !landscape.matches;
  if (!state) return;
  $("chassis").textContent = !fresh() ? "Signal delayed" : !state.online ? "Offline" :
    state.drive_busy ? (held ? "Driving" : "In use") : "Ready";
  const lidar = state.lidar;
  $("lidarState").textContent = lidar?.status === "live" && fresh() ? "Live" :
    lidar?.status === "stale" || lidar?.status === "live" ? "Data delayed" : "Not connected";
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
  name.textContent = sector[0].toUpperCase() + sector.slice(1);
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
  $("cameraState").textContent = "Connecting…";
  while (!run.signal.aborted) {
    const frame = new Image();
    frame.alt = "Raspberry Pi camera";
    let timeout;
    const cancel = () => frame.removeAttribute("src");
    run.signal.addEventListener("abort", cancel, {once:true});
    try {
      frame.src = base + "/frame.jpg?width=640&t=" + Date.now();
      timeout = setTimeout(cancel, 6000);
      await frame.decode();
      if (run.signal.aborted) return;
      $("view").replaceChildren(frame);
      $("cameraState").textContent = "Live";
    } catch {
      if (run.signal.aborted) return;
      $("view").replaceChildren();
      $("cameraState").textContent = "Unavailable";
    } finally {
      clearTimeout(timeout);
      run.signal.removeEventListener("abort", cancel);
    }
    await new Promise(resolve => setTimeout(resolve, frame.naturalWidth ? 100 : 1000));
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
  $("console").hidden = $("disconnect").hidden = true;
  $("message").textContent = message;
}

$("setup").onsubmit = event => {
  event.preventDefault();
  const host = $("host").value.trim();
  if (!/^[a-z0-9.-]+(:[0-9]{1,5})?$/i.test(host)) {
    $("message").textContent = "Enter a hostname or IPv4 address, optionally followed by a port.";
    return;
  }
  disconnect();
  let ws;
  try {
    base = new URL("http://" + host + (host.includes(":") ? "" : ":8080")).origin;
    ws = new WebSocket(base.replace(/^http:/,"ws:") + "/control");
  } catch { disconnect("Invalid address."); return; }
  socket = ws;
  $("setup").hidden = true;
  $("disconnect").hidden = false;
  $("message").textContent = "Connecting…";
  opening = setTimeout(() => disconnect("No response from the Raspberry Pi."), 6000);
  ws.onclose = () => { if (socket === ws) disconnect("Disconnected. Connect again to resume."); };
  ws.onmessage = event => {
    if (socket !== ws) return;
    let next;
    try { next = JSON.parse(event.data); } catch { return; }
    if (!Number.isFinite(next?.ticket) || typeof next.online !== "boolean") return;
    if (!state) {
      clearTimeout(opening);
      localStorage.setItem("pilot.host", host);
      $("console").hidden = false;
      startPreview();
    }
    state = next;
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
    if (button.disabled || held || !event.isPrimary || event.button !== 0 || !fresh() || landscape.matches) return;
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
  if (performance.now() - lastStatus > 3000) return disconnect("Control connection timed out.");
  render();
  if (held && !socket.bufferedAmount) send("hold", held);
}, 100);
window.addEventListener("blur", release);
window.addEventListener("pagehide", () => disconnect());
document.addEventListener("visibilitychange", () => { if (document.hidden) disconnect(); });
landscape.addEventListener("change", render);
