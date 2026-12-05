// SPDX-License-Identifier: Apache-2.0
"use strict";
const db = new Promise((resolve,reject) => {
  const request = indexedDB.open("whistle.patrol",1);
  request.onupgradeneeded = () => request.result.createObjectStore("runs",{keyPath:"id"});
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(request.error);
});
function element(tag,text,style) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (style) el.className = style;
  return el;
}
function date(ms) {
  return new Date(ms).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
}
function summary(run) {
  const issues = run.checks.filter(c => c.issue).length;
  return (run.demo ? "演示 · " : "") + run.checks.length + "/" + run.rooms.length + " 处已检查 · " +
    (issues ? issues + " 处异常" : "已查位置无异常");
}
function report(run) {
  const container = $("reportBody");
  container.replaceChildren(element("p",date(run.started)+" — "+date(run.finished),"meta"),element("p",summary(run)));
  for (const [i,room] of run.rooms.entries()) {
    const check = run.checks[i], card = element("article","");
    card.append(element("h3",room+" · "+(!check ? "未检查" : check.issue ? "异常" : "正常")));
    if (check) {
      card.append(element("small",date(check.at)),element("p",check.note));
      if (check.photo) {
        const image = new Image(); image.alt = room+"巡检留档"; image.src = check.photo; card.append(image);
      } else card.append(element("small","无现场快照"));
    }
    container.append(card);
  }
  $("reportSheet").showModal();
}
function reportRow(run) {
  const row = element("button","","report-row");
  row.append(element("strong",date(run.started)+" 巡检"),element("span",summary(run),"meta"));
  row.onclick = () => report(run);
  return row;
}
const sensors = document.querySelector(".sensor-tools");
const drivingHud = document.querySelector("#livePage .hud-top");

function page(name) {
  if (!$("mappingPage").hidden && state?.mapping?.owner && name !== "mapping") {
    mapCommand("map_pause");
  }
  leaveDriving();
  for (const key of ["live","maps","mapping","plans","reports"]) $(key+"Page").hidden = key !== name;
  const destination = $(name+"Page");
  $("radar").open = false;
  (name === "live" ? drivingHud : destination.querySelector(".screen-head")).prepend(sensors);
  for (const button of $("menu").querySelectorAll("[data-target]")) {
    if (button.dataset.target === (name === "mapping" ? "maps" : name)) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  document.body.classList.toggle("driving", name === "live");
  const showingMap = name === "mapping" || name === "maps";
  if (!showingMap) mapRequest = "";
  if (state) subscribeToMap(showingMap);
  if (name === "live" || name === "mapping") $(name+"Page").append(pad);
  pad.hidden = name === "mapping" && !manualMapDriving();
  if (name !== "live") stopPreview();
  else if (state && !preview) startPreview();
  render();
  window.scrollTo(0,0);
}
for (const b of document.querySelectorAll("dialog .close")) b.onclick = () => b.closest("dialog").close();
function hosts() {
  return JSON.parse(localStorage.getItem("pilot.hosts") || "null") || [localStorage.getItem("pilot.host")].filter(Boolean);
}
function saveHost(host) {
  localStorage.setItem("pilot.hosts",JSON.stringify([host,...hosts().filter(h => h !== host)]));
  localStorage.setItem("pilot.host",host);
}
function connectHost(host) {
  $("host").value = host;
  $("setup").requestSubmit();
}
$("device").onclick = () => {
  leaveDriving();
  $("saved").replaceChildren(...hosts().map(host => {
    const b = element("button",host);
    b.onclick = () => connectHost(host);
    return b;
  }));
  $("saved").hidden = $("search").hidden = !!state;
  $("results").replaceChildren();
  $("deviceSheet").showModal();
};
$("search").onclick = async () => {
  const plugin = window.Capacitor?.Plugins?.PilotDiscovery;
  if (!plugin) { $("connectStatus").textContent = "请在 Android 上搜索，或输入树莓派地址"; return; }
  $("search").disabled = true;
  $("results").replaceChildren();
  $("connectStatus").textContent = "正在搜索…";
  try {
    const {devices = []} = await plugin.find();
    $("connectStatus").textContent = devices.length ? "请选择设备" : "未找到设备";
    for (const id of devices) {
      const b = element("button",id);
      b.onclick = async () => {
        const device = await plugin.find({deviceId:id});
        if (device.host) connectHost(device.host + ":" + device.port);
        else $("connectStatus").textContent = "设备未响应，请重新搜索";
      };
      $("results").append(b);
    }
  } catch { $("connectStatus").textContent = "搜索失败，请重试"; }
  finally { $("search").disabled = false; }
};
$("connectCenter").onclick = () => $("device").click();
for (const handle of document.querySelectorAll(".panel-handle")) {
  handle.oncontextmenu = event => event.preventDefault();
}
$("exitDrive").onclick = () => { leaveDriving(); $("menu").showModal(); };
$("menu").onclick = event => {
  if (event.target === $("menu") && event.clientX < $("menu").getBoundingClientRect().left) $("menu").close();
};
for (const item of $("menu").querySelectorAll("[data-target]")) {
  item.onclick = () => { $("menu").close(); page(item.dataset.target); };
}
$("settingsDevice").onclick = () => { $("menu").close(); $("device").click(); };
$("settingsResolution").onclick = () => { $("menu").close(); $("cameraState").click(); };
$("driveDevice").onclick = () => $("device").click();
(async () => {
  const database = await db;
  const records = await new Promise((resolve, reject) => {
    const request = database.transaction("runs").objectStore("runs").getAll();
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  const finished = records.filter(run => run.finished).sort((a,b) => b.finished-a.finished);
  $("reports").replaceChildren(...(finished.length ? finished.map(reportRow) : [element("p","暂无巡检记录","empty")]));
})().catch(() => { $("reports").textContent = "无法打开本机巡检记录。"; });
page("live");
