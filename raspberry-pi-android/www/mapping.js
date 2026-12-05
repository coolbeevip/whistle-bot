// SPDX-License-Identifier: Apache-2.0
"use strict";
let mapRequest = "", savedMap = null, draftImage = null, renderedImage = null;
let raster = null, selectedEntry = null, mapViewStarted = 0;

function mapCommand(op, fields = {}) {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({op, browser_ms:Date.now(), ticket:state?.ticket, ...fields}));
  }
}

function subscribeToMap(active) {
  mapViewStarted = active ? performance.now() : 0;
  mapCommand("map_view", {active});
}

function manualMapDriving() {
  return !$("mappingPage").hidden && !savedMap && state?.mapping?.owner &&
    state.mapping.mode === "manual" && state.pilot_owner;
}

function drawMap() {
  if (!raster || !renderedImage || $("mappingPage").hidden) return;
  const canvas = $("mapCanvas");
  const width = Math.round(canvas.clientWidth * devicePixelRatio);
  const height = Math.round(canvas.clientHeight * devicePixelRatio);
  if (canvas.width !== width) canvas.width = width;
  if (canvas.height !== height) canvas.height = height;
  const ctx = canvas.getContext("2d");
  ctx.resetTransform();
  ctx.clearRect(0, 0, width, height);
  const scale = .88 * Math.min(canvas.width / raster.width, canvas.height / raster.height);
  const x = (canvas.width - raster.width * scale)/2, y = (canvas.height - raster.height * scale)/2;
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(raster, x, y, raster.width * scale, raster.height * scale);
  if (savedMap) return;
  const {left, top, pose} = renderedImage;
  ctx.translate(x + (pose[0] - left + .5)*scale, y + (top - pose[1] + .5)*scale);
  ctx.rotate(-pose[2]);
  ctx.scale(devicePixelRatio, devicePixelRatio);
  ctx.fillStyle = "#176dc1";
  ctx.strokeStyle = "white";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(12,0);
  ctx.lineTo(-8,-7);
  ctx.lineTo(-5,0);
  ctx.lineTo(-8,7);
  ctx.closePath();
  ctx.fill();
  ctx.stroke();
}

function showRaster(image) {
  if (!image || renderedImage === image) return;
  renderedImage = image;
  const next = new Image();
  next.onload = () => {
    if (renderedImage !== image) return;
    raster = next;
    drawMap();
  };
  next.src = "data:image/png;base64," + image.png;
}
new ResizeObserver(drawMap).observe($("mapCanvas"));

function requestMap(op) {
  savedMap = null;
  mapRequest = op;
  mapCommand(op, {id:state?.mapping?.id});
}

function clearMapConnection(wasConnected) {
  mapViewStarted = 0;
  mapRequest = "";
  selectedEntry = null;
  for (const id of ["mapOptions","nameMap","deleteMapSheet"]) $(id).close();
  savedMap = draftImage = raster = renderedImage = null;
  $("mapList").replaceChildren(element("p","连接小车后可查看地图","empty"));
  $("mapCanvas").width = $("mapCanvas").width;
  $("startManualMap").disabled = $("startAutoMap").disabled = true;
  for (const id of ["continueMap","finishMap","saveMap","resumeMap","previewDraft"]) $(id).hidden = true;
  $("draftReason").textContent = $("mapReason").textContent = wasConnected ? "控制连接已断开" : "";
}

function receiveMap(next) {
  const m = next.mapping;
  if (!m) {
    if (!mapViewStarted) return;
    const waiting = performance.now() - mapViewStarted < 1200;
    const reason = waiting ? "正在读取建图状态…" : "当前车端服务未提供建图，请更新树莓派服务";
    $("draftReason").textContent = $("mapReason").textContent = reason;
    const list = $("mapList");
    const empty = waiting ? "正在读取地图…" : "车端地图库不可用";
    if (list.textContent !== empty) list.replaceChildren(element("p", empty, "empty"));
    $("startAutoMap").disabled = $("startManualMap").disabled = true;
    return;
  }
  if (next.maps) {
    const rows = next.maps.map(entry => {
      const button = element("button",entry.name,"report-row");
      button.onclick = () => mapCommand("map_open", {id:entry.id});
      const more = element("button","更多");
      more.setAttribute("aria-label", entry.name + "的更多操作");
      more.onclick = () => {
        selectedEntry = entry;
        $("mapOptionsTitle").textContent = entry.name;
        $("mapOptions").showModal();
      };
      const row = element("div","","map-row");
      row.append(button, more);
      return row;
    });
    $("mapList").replaceChildren(...(rows.length ? rows : [element("p","暂无已保存地图","empty")]));
  }
  if (next.map_image) draftImage = next.map_image;
  if (savedMap && next.maps) {
    const current = next.maps.find(entry => entry.id === savedMap.id);
    if (current) savedMap.name = current.name;
    else {
      savedMap = null;
      if (!$("mappingPage").hidden) page("maps");
    }
  }
  if (next.saved_map) {
    savedMap = next.saved_map;
    page("mapping");
  }
  if (["map_manual", "map_auto", "map_resume"].includes(mapRequest) && (m.owner || m.phase === "preview")) {
    mapRequest = "";
    page("mapping");
  }
  if (mapRequest === "map_save" && m.phase === "idle") {
    mapRequest = "";
    draftImage = null;
    page("maps");
  }
  if (next.notice) mapRequest = "";
  const paused = m.phase === "paused", preview = m.phase === "preview";
  const available = next.online && next.settled && !next.drive_busy && next.lidar?.status === "live";
  $("startAutoMap").disabled = $("startManualMap").disabled = !available || m.phase !== "idle";
  $("resumeMap").hidden = !paused;
  $("resumeMap").disabled = !available;
  $("previewDraft").hidden = !preview && !paused;
  let reason = next.notice || m.reason;
  if (!reason && m.phase === "idle") {
    if (!next.online) reason = "底盘离线";
    else if (next.lidar?.status !== "live") reason = "等待实时雷达数据";
    else if (!next.settled) reason = "等待小车停稳";
    else if (next.drive_busy) reason = "底盘控制被占用";
  }
  $("draftReason").textContent = reason;
  if ($("mappingPage").hidden) return;
  $("mapTitle").textContent = savedMap ? savedMap.name : preview ? "地图草稿" : m.mode === "auto" ? "自动探索建图" : "手动遥控建图";
  $("mapReason").textContent = next.notice || (savedMap ? "" : m.reason);
  $("continueMap").textContent = preview && m.mode === "auto" ? "继续探索" : "继续建图";
  $("continueMap").hidden = !!savedMap || !(paused || (preview && m.mode === "auto"));
  $("continueMap").disabled = !available;
  $("finishMap").hidden = !!savedMap || (!m.owner && !paused);
  $("saveMap").hidden = !!savedMap || !preview;
  pad.hidden = !manualMapDriving();
  showRaster(savedMap?.image || draftImage);
}

$("startAutoMap").onclick = () => requestMap("map_auto");
$("startManualMap").onclick = () => requestMap("map_manual");
$("continueMap").onclick = $("resumeMap").onclick = () => requestMap("map_resume");
$("previewDraft").onclick = () => {
  savedMap = null;
  page("mapping");
  receiveMap(state);
};
$("finishMap").onclick = () => {
  release();
  mapCommand("map_finish", {id:state?.mapping?.id});
};
$("saveMap").onclick = () => {
  selectedEntry = null;
  $("mapName").value = "";
  $("nameMap").showModal();
};
$("renameMap").onclick = () => {
  $("mapOptions").close();
  $("mapName").value = selectedEntry.name;
  $("nameMap").showModal();
  $("mapName").select();
};
$("deleteMap").onclick = () => {
  $("mapOptions").close();
  $("deleteMapTitle").textContent = "删除「" + selectedEntry.name + "」？";
  $("deleteMapSheet").showModal();
};
$("confirmDeleteMap").onclick = () => {
  mapCommand("map_delete", {id:selectedEntry.id});
  selectedEntry = null;
  $("deleteMapSheet").close();
};
$("mapNameForm").onsubmit = event => {
  event.preventDefault();
  const name = $("mapName").value.trim();
  if (!name) return;
  if (selectedEntry) {
    mapCommand("map_rename", {id:selectedEntry.id, name});
    selectedEntry = null;
  } else {
    mapRequest = "map_save";
    mapCommand("map_save", {id:state?.mapping?.id, name});
  }
  $("nameMap").close();
};
