// SPDX-License-Identifier: Apache-2.0
"use strict";
let records = [], active, loaded = false, saving = false;
let rooms = JSON.parse(localStorage.getItem("pilot.rooms") || '["客厅","厨房","玄关"]');
const db = new Promise((resolve,reject) => {
  const request = indexedDB.open("whistle.patrol",1);
  request.onupgradeneeded = () => request.result.createObjectStore("runs",{keyPath:"id"});
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(request.error);
});
async function storeRun(run) {
  const database = await db;
  return new Promise((resolve,reject) => {
    const tx = database.transaction("runs","readwrite");
    tx.objectStore("runs").put(run);
    tx.oncomplete = resolve;
    tx.onabort = () => reject(tx.error);
  });
}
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
function patrolRender() {
  const route = active?.rooms || rooms;
  const n = active?.checks.length || 0;
  const sameDevice = !!state && (!active || (active.host === base && active.demo === !!state.demo));
  $("routeTitle").textContent = active ? "巡检进行中" : "全屋巡检";
  $("routeCount").textContent = active ? (active.demo ? "演示 · " : "") + n+"/"+route.length+" 处已检查" : route.length+" 个检查位置 · 手动遥控";
  $("route").replaceChildren(...route.map((room,i) => element("li",room+(i<n?"　✓":""),i<n?"done":"")));
  $("start").textContent = active ? "继续巡检" : "开始巡检";
  $("start").disabled = !loaded || saving;
  $("editRoute").hidden = !!active;
  $("endEarly").hidden = !active;
  $("patrolProgress").hidden = !active;
  $("liveContext").textContent = active ? "巡检位置 "+(n+1)+" / "+route.length : "";
  $("liveTitle").textContent = active ? route[n] : "";
  $("assessment").hidden = !active;
  $("normal").disabled = $("issue").disabled = saving || !sameDevice;
  const finished = records.filter(r=>r.finished).sort((a,b)=>b.finished-a.finished);
  $("reports").replaceChildren(...(finished.length ? finished.map(reportRow) : [element("p","还没有巡检记录","empty")]));
  $("recent").replaceChildren(finished.length ? reportRow(finished[0]) : element("p","完成巡检后，可在这里回看结果和现场照片。","empty"));
}
function page(name) {
  leaveDriving();
  for (const key of ["home","live","plans","reports"]) $(key+"Page").hidden = name !== key;
  for (const b of document.querySelectorAll("nav button")) {
    if (b.dataset.page === name) b.setAttribute("aria-current","page"); else b.removeAttribute("aria-current");
  }
  const driving = name === "live";
  document.body.classList.toggle("driving", driving);
  $(driving ? "driveCamera" : "homeCamera").append($("camera"));
  $("expandCamera").hidden = driving;
  if (name === "reports" || name === "plans") stopPreview();
  else if (state && !preview) startPreview();
  render(); patrolRender(); window.scrollTo(0,0);
}
for (const b of document.querySelectorAll("nav button")) b.onclick = () => page(b.dataset.page);
$("expandCamera").onclick = () => {
  $("largeCamera").append($("camera"));
  $("expandCamera").hidden = true;
  $("cameraSheet").showModal();
};
$("cameraSheet").onclose = () => {
  $("homeCamera").append($("camera"));
  $("expandCamera").hidden = false;
  $("expandCamera").focus();
};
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
$("assessment").onclick = () => { release(); $("checkSheet").showModal(); render(); };
$("editRoute").onclick = () => { $("rooms").value = rooms.join("\n"); $("routeError").textContent=""; $("routeSheet").showModal(); };
$("saveRoute").onclick = () => {
  const names = $("rooms").value.split("\n").map(s=>s.trim()).filter(Boolean);
  if (!names.length || names.length>20 || names.some(s=>s.length>32)) {
    $("routeError").textContent="请填写 1 至 20 个位置，每个名称最多 32 字。"; return;
  }
  localStorage.setItem("pilot.rooms",JSON.stringify(names));
  rooms=names; $("routeSheet").close(); patrolRender();
};
async function persist(run) {
  if (saving) return false;
  saving=true; patrolRender();
  try {
    await storeRun(run);
    records = [run,...records.filter(r=>r.id!==run.id)];
    active = run.finished ? null : run;
    return true;
  } catch {
    $("message").textContent="巡检记录保存失败，请检查手机存储空间后重试。";
    return false;
  } finally { saving=false; patrolRender(); }
}
$("start").onclick = async () => {
  if (!state) { $("deviceSheet").showModal(); return; }
  if (active && (active.host !== base || active.demo !== !!state.demo)) {
    $("connectStatus").textContent="请连接本次巡检使用的设备 "+active.host;
    $("deviceSheet").showModal(); return;
  }
  if (!active && !await persist({id:Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-"),started:Date.now(),host:base,demo:!!state.demo,rooms:[...rooms],checks:[]})) return;
  page("live");
};
function snapshot() {
  const frame=$("view").firstElementChild;
  if (!frame || performance.now()-Number(frame.dataset.at)>2000) return null;
  const canvas=document.createElement("canvas");
  canvas.width=frame.naturalWidth; canvas.height=frame.naturalHeight;
  try {
    canvas.getContext("2d").drawImage(frame,0,0);
    return canvas.toDataURL("image/jpeg",.78);
  } catch { return null; }
}
async function check(issue) {
  if (!active || saving || !fresh() || active.host!==base || active.demo!==!!state.demo) return;
  const note=$("note").value.trim();
  if (issue && !note) { $("note").setCustomValidity("请描述发现的异常"); $("note").reportValidity(); return; }
  release();
  const now=Date.now(), run={...active,checks:[...active.checks,{at:now,issue,note,photo:snapshot()}]};
  if (run.checks.length===run.rooms.length) run.finished=now;
  if (!await persist(run)) return;
  $("note").value="";
  $("checkSheet").close();
  if (run.finished) { page("reports"); report(run); } else window.scrollTo(0,0);
}
$("endEarly").onclick=()=>$("endSheet").showModal();
$("confirmEnd").onclick=async()=>{
  if (!active || saving) return;
  const run={...active,finished:Date.now()};
  if (!await persist(run)) return;
  $("note").value=""; $("endSheet").close(); page("reports"); report(run);
};
$("note").oninput=()=>$("note").setCustomValidity("");
$("normal").onclick=()=>check(false);
$("issue").onclick=()=>check(true);
$("allReports").onclick=()=>page("reports");
$("today").textContent=new Date().toLocaleDateString("zh-CN",{month:"long",day:"numeric",weekday:"long"});
(async()=>{
  const database=await db;
  records=await new Promise((resolve,reject)=>{
    const r=database.transaction("runs").objectStore("runs").getAll();
    r.onsuccess=()=>resolve(r.result); r.onerror=()=>reject(r.error);
  });
  active=records.find(r=>!r.finished); loaded=true; patrolRender();
})().catch(()=>{ $("message").textContent="无法打开本机巡检记录。"; });
page("live");
