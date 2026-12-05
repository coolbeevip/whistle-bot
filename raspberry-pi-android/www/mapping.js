// SPDX-License-Identifier: Apache-2.0
"use strict";
let mapRequest = "", savedMap = null, draftImage = null, renderedImage = null;
let pendingImage = null, raster = null, selectedEntry = null, mapViewStarted = 0;
let pendingMapStart = null, pickingPoint = false, pointSelection = null, pointTouch = null;

function mapCommand(op, fields = {}) {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({op, browser_ms:Date.now(), ticket:state?.ticket, ...fields}));
  }
}

function subscribeToMap(active) {
  if (!active) {
    pendingMapStart = null;
    pickingPoint = false;
    pointSelection = pointTouch = null;
    $("namePoint").close();
  }
  mapViewStarted = active ? performance.now() : 0;
  mapCommand("map_view", {active});
}

function manualMapDriving() {
  return !$("mappingPage").hidden && !savedMap && state?.mapping?.owner &&
    state.mapping.mode === "manual" && state.pilot_owner;
}

const mapCanvas = $("mapCanvas");
const mapTouches = new Map();
let viewMode = "fit", mapKey = "", mapCamera = null;

function mapFrame() {
  const w = mapCanvas.clientWidth, h = mapCanvas.clientHeight;
  const {left, top, pose, cell_mm} = renderedImage;
  // Camera positions are in map cells, so extending a draft cannot shift a panned view.
  const middle = {x:left + (raster.width - 1)/2, y:top - (raster.height - 1)/2};
  if (viewMode === "free" && mapCamera) return mapCamera;
  if (viewMode === "fit") {
    const topEdge = Math.max($("mapTitle").parentElement.getBoundingClientRect().bottom,
      $("mapOverview").getBoundingClientRect().bottom) + 6;
    const bottomEdge = Math.min(h - 8, $("mapActions").parentElement.getBoundingClientRect().top - 6);
    const leftEdge = !pad.hidden && !savedMap ? pad.getBoundingClientRect().right + 8 : 12;
    const scale = Math.min((w - leftEdge - 26)/raster.width, Math.max(32, bottomEdge - topEdge)/raster.height);
    return {scale, x:middle.x - (leftEdge - 26)/(2*scale), y:middle.y + (topEdge + bottomEdge - h)/(2*scale)};
  }
  const scale = w * (cell_mm || 50) / 6500;
  return {x:savedMap ? middle.x : pose[0], y:savedMap ? middle.y : pose[1], scale};
}

function drawMap() {
  if (!raster || !renderedImage || $("mappingPage").hidden) return;
  const canvas = mapCanvas;
  const w = canvas.clientWidth, h = canvas.clientHeight, dpr = devicePixelRatio;
  const width = Math.round(w * dpr), height = Math.round(h * dpr);
  if (!width || !height) return;
  if (canvas.width !== width) canvas.width = width;
  if (canvas.height !== height) canvas.height = height;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.globalAlpha = 1;
  ctx.clearRect(0, 0, w, h);
  const frame = mapFrame(), scale = frame.scale;
  const {left, top, pose, cell_mm} = renderedImage;
  const originX = w/2 - frame.x*scale, originY = h/2 + frame.y*scale;
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(raster, originX + (left-.5)*scale, originY - (top+.5)*scale,
    raster.width * scale, raster.height * scale);
  // Metre grid aligned to the vehicle's odometry frame.
  let interval = scale * 1000/(cell_mm || 50);
  while (interval < 32) interval *= 2;
  ctx.beginPath();
  for (let x = originX % interval; x <= w; x += interval) { ctx.moveTo(x,0); ctx.lineTo(x,h); }
  for (let y = originY % interval; y <= h; y += interval) { ctx.moveTo(0,y); ctx.lineTo(w,y); }
  ctx.strokeStyle = "rgba(42,61,73,.15)";
  ctx.lineWidth = 1;
  ctx.stroke();
  if (renderedImage.home) {
    const [x, y, yaw] = renderedImage.home.pose;
    ctx.save();
    ctx.translate(originX + x*scale, originY - y*scale);
    ctx.strokeStyle = "#07624d";
    ctx.fillStyle = "#07624d";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(0, 0, 11, 0, 2*Math.PI);
    ctx.stroke();
    ctx.font = "bold 13px sans-serif";
    ctx.strokeStyle = "white";
    ctx.strokeText("Home", 13, -10);
    ctx.fillText("Home", 13, -10);
    ctx.rotate(-yaw);
    ctx.beginPath();
    ctx.moveTo(18, 0);
    ctx.lineTo(10, -4);
    ctx.lineTo(10, 4);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }
  for (const point of renderedImage.points || []) {
    const x = originX + point.x*scale, y = originY - point.y*scale;
    ctx.beginPath();
    ctx.arc(x, y, 5, 0, 2*Math.PI);
    ctx.fillStyle = "#126ca1";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "white";
    ctx.stroke();
    ctx.font = "bold 13px sans-serif";
    ctx.strokeText(point.name, x + 8, y + 4);
    ctx.fillText(point.name, x + 8, y + 4);
  }
  if (savedMap) {
    if (!state?.mapping?.can_extend) return;
    ctx.globalAlpha = .7;
  }
  ctx.translate(originX + pose[0]*scale, originY - pose[1]*scale);
  ctx.rotate(-pose[2]);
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

function setMapView(mode) {
  viewMode = mode;
  $("mapOverview").textContent = mode === "fit" ? (savedMap ? "放大" : "回到小车") : "全图";
}
$("mapOverview").onclick = () => {
  setMapView(viewMode === "fit" ? "follow" : "fit");
  drawMap();
};

function touchGeometry() {
  const [a,b] = mapTouches.values();
  if (!b) return {x:a.x, y:a.y, distance:0};
  return {x:(a.x+b.x)/2, y:(a.y+b.y)/2, distance:Math.hypot(a.x-b.x, a.y-b.y)};
}
mapCanvas.onpointerdown = event => {
  if (!raster || mapTouches.size >= 2 || event.button !== 0) return;
  pointTouch = pickingPoint && !mapTouches.size ? {x:event.clientX, y:event.clientY, id:event.pointerId} : null;
  mapCanvas.setPointerCapture(event.pointerId);
  mapTouches.set(event.pointerId, {x:event.clientX, y:event.clientY});
};
mapCanvas.onpointermove = event => {
  if (!mapTouches.has(event.pointerId) || !raster) return;
  if (pointTouch && Math.hypot(event.clientX-pointTouch.x, event.clientY-pointTouch.y) > 6) pointTouch = null;
  if (pointTouch) return;
  const prev = touchGeometry();
  mapTouches.set(event.pointerId, {x:event.clientX, y:event.clientY});
  const next = touchGeometry(), frame = mapFrame();
  const scale = prev.distance > 0 && next.distance > 0
    ? Math.max(.12, Math.min(64, frame.scale * next.distance/prev.distance)) : frame.scale;
  const cx = mapCanvas.clientWidth/2, cy = mapCanvas.clientHeight/2;
  mapCamera = {scale, x:frame.x + (prev.x-cx)/frame.scale - (next.x-cx)/scale,
    y:frame.y - (prev.y-cy)/frame.scale + (next.y-cy)/scale};
  setMapView("free");
  drawMap();
};
mapCanvas.onlostpointercapture = mapCanvas.onpointercancel = mapCanvas.onpointerup = event => {
  if (event.type === "pointerup" && pickingPoint && pointTouch?.id === event.pointerId) {
    const rect = mapCanvas.getBoundingClientRect(), frame = mapFrame();
    const x = Math.round(frame.x + (event.clientX-rect.left-rect.width/2)/frame.scale);
    const y = Math.round(frame.y - (event.clientY-rect.top-rect.height/2)/frame.scale);
    pointSelection = {id:savedMap?.id || state.mapping.id, draft:!savedMap, x, y};
    pickingPoint = false;
    $("pointName").value = "";
    $("namePoint").showModal();
    $("pointName").focus();
  }
  pointTouch = null;
  mapTouches.delete(event.pointerId);
};

function showRaster(image) {
  if (!image || pendingImage === image) return;
  pendingImage = image;
  const next = new Image();
  next.onload = () => {
    if (pendingImage !== image) return;
    renderedImage = image;
    $("mapOverview").disabled = false;
    raster = next;
    drawMap();
  };
  next.src = "data:image/png;base64," + image.png;
}
const mapLayout = new ResizeObserver(drawMap);
for (const control of [mapCanvas, $("mapActions").parentElement, $("mapTitle").parentElement, pad]) {
  mapLayout.observe(control);
}

function requestMap(op, id = state?.mapping?.id, atHome = false) {
  // Use the next ticket from this connection. A tap can arrive near the end of the last ticket's life.
  pendingMapStart = {op, id, atHome, ticket:state?.ticket, until:performance.now() + 1000};
}

function clearMapConnection(wasConnected) {
  mapViewStarted = 0;
  mapRequest = "";
  pendingMapStart = null;
  selectedEntry = pointSelection = pointTouch = null;
  pickingPoint = false;
  for (const id of ["mapOptions","nameMap","namePoint","deleteMapSheet","discardDraftSheet"]) $(id).close();
  savedMap = draftImage = raster = renderedImage = pendingImage = null;
  mapKey = "";
  mapTouches.clear();
  $("mapOverview").disabled = true;
  $("mapList").replaceChildren(element("p","连接小车后可查看地图","empty"));
  $("mapCanvas").width = $("mapCanvas").width;
  $("startManualMap").disabled = $("startAutoMap").disabled = true;
  for (const id of ["mapSpeedControl","extendMap","markPoint","continueMap","continueHome","finishMap","saveMap","discardMap","resumeMap","resumeHome","previewDraft"]) $(id).hidden = true;
  $("draftReason").textContent = $("mapReason").textContent = wasConnected ? "控制连接已断开" : "";
}

function receiveMap(next) {
  const m = next.mapping;
  if (!m) {
    $("mapSpeedControl").hidden = true;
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
  if (next.saved_map && savedMap?.id === next.saved_map.id) savedMap = next.saved_map;
  if (next.saved_map && !$("mapsPage").hidden) {
    savedMap = next.saved_map;
    page("mapping");
  }
  if (["map_manual", "map_auto", "map_resume", "map_extend"].includes(mapRequest) && m.owner) {
    savedMap = null;
    mapRequest = "";
    page("mapping");
  }
  const discardSheet = $("discardDraftSheet");
  if (discardSheet.open && (!m.can_discard || discardSheet.dataset.draft !== m.id)) discardSheet.close();
  if (!savedMap && !$("mappingPage").hidden && m.phase === "idle") {
    mapRequest = "";
    draftImage = pendingImage = renderedImage = raster = null;
    mapCanvas.width = mapCanvas.width;
    page("maps");
  }
  if (next.notice) mapRequest = "";
  const paused = m.phase === "paused", preview = m.phase === "preview";
  const available = next.online && next.settled && !next.drive_busy && next.lidar?.status === "live";
  $("startAutoMap").disabled = $("startManualMap").disabled = !available || m.phase !== "idle";
  $("resumeMap").hidden = !paused;
  $("resumeMap").disabled = !available;
  $("resumeHome").hidden = !paused || !m.has_home;
  $("resumeHome").disabled = !available;
  $("previewDraft").hidden = !preview && !paused;
  let reason = next.notice;
  if (pendingMapStart && next.ticket !== pendingMapStart.ticket) {
    const {op, id, atHome, until} = pendingMapStart;
    pendingMapStart = null;
    if (performance.now() <= until && !document.hidden && mapViewStarted && !socket?.bufferedAmount) {
      mapRequest = op;
      mapCommand(op, {id, at_home:atHome});
    } else {
      reason = "连接延迟，请重试";
    }
  }
  if (!reason && (paused || preview || m.phase === "idle") && !available) {
    if (!next.online) reason = "底盘离线";
    else if (next.lidar?.status !== "live") reason = "等待实时雷达数据";
    else if (!next.settled) reason = "等待小车停稳";
    else reason = "底盘控制被占用";
  }
  reason = reason || m.reason;
  if (!reason && m.supports_home) {
    if (m.phase === "idle" && !savedMap) reason = "把车停在好记的位置再开始，起点和朝向将记为 Home";
    if (m.phase === "running" && !m.has_home) reason = "此图未记录可定位的 Home，暂停后可从停车处继续";
  }

  $("draftReason").textContent = reason;
  if ($("mappingPage").hidden) return;
  $("mapTitle").textContent = savedMap ? savedMap.name : preview ? "地图草稿" : m.mode === "auto" ? "自动探索建图" : "手动遥控建图";
  $("mapReason").textContent = !savedMap && paused && reason ? "已暂停 · " + reason : savedMap ? next.notice || "" : reason;
  $("mapSpeedControl").hidden = !!savedMap || !m.owner || m.mode !== "auto" || !Number.isInteger(m.speed_cap_mm_s);
  if (!$("mapSpeedControl").hidden) $("mapSpeed").value = String(m.speed_cap_mm_s);
  $("markPoint").hidden = !m.supports_points || !(savedMap || m.id && (m.owner || paused || preview));
  $("markPoint").textContent = pickingPoint ? "取消标点" : "标点";
  if (pickingPoint) $("mapReason").textContent = "点选地图上已探明的空地";
  $("extendMap").hidden = !savedMap || !m.can_extend || m.phase !== "idle";
  $("extendMap").disabled = !available;
  $("continueMap").textContent = preview && m.mode === "auto" ? "继续探索" : "继续建图";
  $("continueMap").hidden = !!savedMap || !(paused || preview);
  $("continueMap").disabled = !available;
  $("continueHome").hidden = savedMap ? !(m.supports_home && savedMap.image?.home && m.phase === "idle")
                                     : !(m.has_home && (paused || preview));
  $("continueHome").disabled = !available;
  $("finishMap").hidden = !!savedMap || (!m.owner && !paused);
  $("saveMap").hidden = !!savedMap || !preview;
  $("discardMap").hidden = !!savedMap || !m.can_discard;
  pad.hidden = !manualMapDriving();
  const key = (savedMap ? "saved:" + savedMap.id : "draft:" + m.id);
  if (key !== mapKey) {
    pickingPoint = false;
    pointTouch = pointSelection = null;
    $("namePoint").close();
    mapKey = key;
    mapTouches.clear();
    mapCamera = null;
    setMapView("fit");
    drawMap();
  }
  showRaster(savedMap?.image || draftImage);
}

$("mapSpeed").onchange = () => mapCommand("map_speed", {id:state?.mapping?.id, speed_mm_s:Number($("mapSpeed").value)});
$("markPoint").onclick = () => {
  if (!raster) return;
  if (!pickingPoint) {
    mapCamera = mapFrame();
    setMapView("free");
  }
  pickingPoint = !pickingPoint;
  receiveMap(state);
};
$("pointForm").onsubmit = event => {
  event.preventDefault();
  const name = $("pointName").value.trim();
  if (pointSelection && name) mapCommand("map_point", {...pointSelection, name});
  $("namePoint").close();
};
$("extendMap").onclick = () => requestMap("map_extend", savedMap.id);
$("startAutoMap").onclick = () => requestMap("map_auto");
$("startManualMap").onclick = () => requestMap("map_manual");
$("continueMap").onclick = $("resumeMap").onclick = () => requestMap("map_resume");
$("resumeHome").onclick = () => requestMap("map_resume", state.mapping.id, true);
$("continueHome").onclick = () => savedMap ? requestMap("map_extend", savedMap.id, true)
                                           : requestMap("map_resume", state.mapping.id, true);
$("previewDraft").onclick = () => {
  savedMap = null;
  page("mapping");
  receiveMap(state);
};
$("finishMap").onclick = () => {
  pendingMapStart = null;
  release();
  mapCommand("map_finish", {id:state?.mapping?.id});
};
$("discardMap").onclick = () => {
  const sheet = $("discardDraftSheet");
  sheet.dataset.draft = state.mapping.id;
  sheet.showModal();
};
$("confirmDiscardDraft").onclick = () => {
  const sheet = $("discardDraftSheet");
  requestMap("map_discard", sheet.dataset.draft);
  sheet.close();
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
