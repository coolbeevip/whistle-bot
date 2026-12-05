# SPDX-License-Identifier: Apache-2.0
import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from copy import copy
import base64
import json
import math
import os
import sqlite3
import struct
import uuid
import zlib
from pathlib import Path

import numpy as np

from exploration import DEFAULT_MAP_SPEED, MAP_SPEED_LIMITS, Explorer
from lidar import DRIVE_SCAN_MAX_AGE_S
from scan_matching import BEAMS, Keyframe, ScanMatcher, rotate

CELL_MM = 50
MAX_SPAN = 1024


def ray_cells(x, y, end_x, end_y):
    dx, dy = abs(end_x - x), -abs(end_y - y)
    sx, sy = (1 if x < end_x else -1), (1 if y < end_y else -1)
    error = dx + dy
    while (x, y) != (end_x, end_y):
        yield x, y
        step = 2 * error
        if step >= dy:
            error += dy
            x += sx
        if step <= dx:
            error += dx
            y += sy


def grayscale_png(width, height, pixels):
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload)))
    rows = b"".join(b"\0" + pixels[y:y + width] for y in range(0, len(pixels), width))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 1)) + chunk(b"IEND", b"")


class Grid:
    def __init__(self, pose):
        self.origin = pose[:2]
        self.matcher = ScanMatcher(pose)
        self.pose = (0, 0, pose[2])
        self.cells = {}
        self.bounds = (0, 0, 0, 0)
        self.image = None
        self.revision = 0
        self.points = []
        self.last_ranges = None
        self.home = None

    def capture_home(self, ranges, mast_bins):
        mm = np.asarray(ranges)
        valid = (mm >= 100) & (mm <= 8000)
        valid[list(mast_bins)] = False
        if np.count_nonzero(valid) >= 40 and Keyframe(self.matcher.pose, BEAMS*mm[:, None], valid).observable():
            self.home = dict(pose=self.pose, ranges=np.where(valid, mm, 0).tolist())

    def next_scan(self, pose, ranges, mast_bins):
        # Publish a complete grid at once; the control loop keeps the previous
        # one while registration, rasterization and PNG encoding are in flight.
        grid = copy(self)
        grid.cells = self.cells.copy()
        grid.matcher = copy(self.matcher)
        grid.matcher.frames = list(self.matcher.frames)
        grid.scan(pose, ranges, mast_bins)
        grid.snapshot()
        return grid

    def scan(self, pose, ranges, mast_bins=()):
        pose = self.matcher.update(pose, ranges, mast_bins)
        if not self.matcher.aligned:
            # Keep the last registered grid and pose together until reacquired.
            return
        x = (pose[0] - self.origin[0]) / CELL_MM
        y = (pose[1] - self.origin[1]) / CELL_MM
        start = round(x), round(y)
        endpoints = []
        for index, mm in enumerate(ranges):
            endpoint = None
            if 100 <= mm <= 8000:
                angle = pose[2] - math.radians(index * 2)
                endpoint = (round(x + math.cos(angle) * mm / CELL_MM),
                            round(y + math.sin(angle) * mm / CELL_MM))
            endpoints.append(endpoint)
        hits = {point for point in endpoints if point is not None}
        for index, point in enumerate(endpoints):
            previous = endpoints[index-1]
            if point and previous and abs(ranges[index] - ranges[index-1]) <= CELL_MM:
                hits.update(ray_cells(*previous, *point))
        if not hits:
            raise ValueError("雷达缺少有效回波")
        left, bottom, right, top = self.bounds
        for cx, cy in hits | {start}:
            left, bottom = min(left, cx), min(bottom, cy)
            right, top = max(right, cx), max(top, cy)
        if right - left >= MAX_SPAN or top - bottom >= MAX_SPAN:
            raise ValueError("地图达到大小上限")
        xs, ys = zip(start, *hits)
        x0, y0 = min(xs), min(ys)
        yy, xx = np.ogrid[y0:max(ys)+1, x0:max(xs)+1]
        dx, dy = xx - x, yy - y
        bearing = np.remainder(np.degrees(pose[2] - np.arctan2(dy, dx)) / 2, 180)
        bins = bearing.astype(np.intp) % 180
        scan = np.asarray(ranges)
        observed = np.minimum(scan, np.roll(scan, -1))[bins]
        distance = np.hypot(dx, dy) * CELL_MM
        free = (observed >= 100) & (distance < observed)
        # An isolated beam still observes its traversed cells.
        for end in hits:
            for cx, cy in ray_cells(*start, *end):
                free[cy-y0, cx-x0] = True
        if mast_bins:
            shadow = np.zeros(180, dtype=bool)
            shadow[list(mast_bins)] = True
            free[shadow[(bearing + .5).astype(np.intp) % 180]] = False
        free[start[1]-y0, start[0]-x0] = True
        for cx, cy in hits:
            free[cy-y0, cx-x0] = False
        rows, cols = free.nonzero()
        for cx, cy in zip((cols+x0).tolist(), (rows+y0).tolist()):
            previous = self.cells.get((cx, cy), 0)
            if previous > 0 and observed[cy-y0, cx-x0] < distance[cy-y0, cx-x0] + CELL_MM:
                continue
            self.cells[cx, cy] = max(-4, previous - 3)
        for cell in hits:
            self.cells[cell] = min(8, max(0, self.cells.get(cell, 0)) + 3)
        self.bounds = left, bottom, right, top
        self.last_ranges = list(ranges)
        for index in mast_bins:
            self.last_ranges[index] = 0
        self.pose = x, y, pose[2]
        self.image = None
        self.revision += 1

    @classmethod
    def from_image(cls, image):
        # Maps in the library use our single-IDAT, unfiltered grayscale format.
        w, h = image["width"], image["height"]
        if not (0 < w <= MAX_SPAN and 0 < h <= MAX_SPAN and image["cell_mm"] == CELL_MM):
            raise ValueError("地图尺寸不受支持")
        png = base64.b64decode(image["png"], validate=True)
        if png[37:41] != b"IDAT":
            raise ValueError("地图图像格式不受支持")
        size = int.from_bytes(png[33:37], "big")
        rows = zlib.decompressobj().decompress(png[41:41+size], (w+1)*h+1)
        pixels = np.frombuffer(rows, np.uint8).reshape(h, w+1)[:, 1:]
        grid = cls((0, 0, 0))
        left, top = image["left"], image["top"]
        grid.bounds = left, top-h+1, left+w-1, top
        rr, cc = np.where(pixels != 166)
        grid.cells = dict(zip(zip((cc+left).tolist(), (top-rr).tolist()),
                              np.where(pixels[rr, cc] == 45, 6, -4).tolist()))
        grid.pose = tuple(image["pose"])
        grid.points = list(image.get("points", []))
        grid.home = image.get("home")
        return grid

    def reference_scan(self):
        if self.last_ranges is not None:
            return self.last_ranges
        # Older saved maps retain a raster and the last vehicle pose.
        x, y, yaw = self.pose
        rays = rotate(BEAMS, yaw)
        ranges = []
        for dx, dy in rays:
            distance = 0
            for step in range(2, 161):
                score = self.cells.get((round(x + step*dx), round(y + step*dy)))
                if score is None:
                    break
                if score > 0:
                    distance = step * CELL_MM
                    break
            ranges.append(distance)
        return ranges

    def relocalize(self, raw, ranges, mast_bins, *, at_home=False):
        x, y, yaw = self.home["pose"] if at_home else self.pose
        anchor = (self.origin[0]+x*CELL_MM, self.origin[1]+y*CELL_MM, yaw)
        reference = np.asarray(self.home["ranges"] if at_home else self.reference_scan())
        keyframe = Keyframe(anchor, BEAMS*reference[:, None], reference >= 100)
        mm = np.asarray(ranges)
        valid = (mm >= 100) & (mm <= 8000)
        valid[list(mast_bins)] = False
        if not keyframe.observable() or np.count_nonzero(valid) < 40:
            return False
        points = (BEAMS*mm[:, None])[valid]
        pose = keyframe.relocalize(points)
        if pose is None:
            return False
        self.matcher = ScanMatcher(pose)
        self.matcher.raw = tuple(raw)
        self.matcher.frames.append(keyframe)
        current = Keyframe(pose, BEAMS*mm[:, None], valid)
        if current.observable():
            self.matcher.frames.append(current)
        if at_home:
            self.pose = ((pose[0]-self.origin[0])/CELL_MM, (pose[1]-self.origin[1])/CELL_MM, pose[2])
            self.last_ranges = np.where(valid, mm, 0).tolist()
            self.image = None
            self.revision += 1
        return True

    def add_point(self, point):
        x, y, name = point.get("x"), point.get("y"), point.get("name")
        if type(x) is not int or type(y) is not int or self.cells.get((x, y), 1) > 0:
            raise ValueError("请在地图上已探明的空地标点")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 32:
            raise ValueError("请输入 1 至 32 个字的点位名称")
        name = name.strip()
        if any(p["name"] == name for p in self.points):
            raise ValueError("当前地图已有同名点位")
        self.points.append(dict(id=uuid.uuid4().hex, name=name, x=x, y=y))
        if self.image is not None:
            self.image = dict(self.image, points=list(self.points))
        self.revision += 1

    def snapshot(self):
        if self.image is None:
            left, bottom, right, top = self.bounds
            width, height = right - left + 1, top - bottom + 1
            pixels = bytearray([166]) * (width * height)
            for (x, y), score in self.cells.items():
                pixels[(top - y) * width + x - left] = 45 if score > 0 else 240
            png = grayscale_png(width, height, pixels)
            self.image = dict(left=left, top=top, width=width, height=height,
                              cell_mm=CELL_MM, pose=self.pose, points=list(self.points), png=base64.b64encode(png).decode())
            if self.home:
                self.image["home"] = self.home
        return self.image


class MapStore:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.environ.get("ROVER_MAPS", Path.home() / ".local/share/whistle-rover/maps"))

    def connection(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.directory / "maps.sqlite", timeout=0)
        db.execute("CREATE TABLE IF NOT EXISTS maps (id TEXT PRIMARY KEY, name TEXT NOT NULL, image TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS map_saves (draft_id TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS draft (slot INTEGER PRIMARY KEY, id TEXT UNIQUE, data TEXT NOT NULL)")
        return db

    def checkpoint(self, key, mode, phase, image, ranges, speed_cap=DEFAULT_MAP_SPEED):
        payload = dict(mode=mode, phase=phase, image=image, ranges=ranges, speed_cap=speed_cap)
        with closing(self.connection()) as db, db:
            db.execute("INSERT OR REPLACE INTO draft VALUES (1,?,?)", (key, json.dumps(payload)))

    def load_draft(self):
        with closing(self.connection()) as db:
            row = db.execute("SELECT id,data FROM draft WHERE slot=1").fetchone()
            return (row[0], json.loads(row[1])) if row else None

    def forget(self, key):
        with closing(self.connection()) as db, db:
            db.execute("DELETE FROM draft WHERE id=?", (key,))

    def mark(self, key, point):
        with closing(self.connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT image FROM maps WHERE id=?", (key,)).fetchone()
            if not row:
                raise ValueError("地图不存在")
            image = json.loads(row[0])
            grid = Grid.from_image(image)
            grid.add_point(point)
            image["points"] = grid.points
            db.execute("UPDATE maps SET image=? WHERE id=?", (json.dumps(image), key))

    def entries(self):
        with closing(self.connection()) as db:
            return [dict(id=key, name=name) for key, name in db.execute("SELECT id,name FROM maps ORDER BY rowid DESC")]

    def read(self, key):
        with closing(self.connection()) as db:
            row = db.execute("SELECT name,image FROM maps WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("地图不存在")
        return dict(id=key, name=row[0], image=json.loads(row[1]))

    @staticmethod
    def name(value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("请输入地图名称")
        return value.strip()

    def was_saved(self, key):
        with closing(self.connection()) as db:
            return bool(db.execute("SELECT 1 FROM map_saves WHERE draft_id=?", (key,)).fetchone())

    def save(self, key, name, grid, *, target=None):
        name = self.name(name)
        with closing(self.connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM map_saves WHERE draft_id=?", (key,)).fetchone():
                return
            image = json.dumps(dict(grid.snapshot(), reference=grid.last_ranges))
            if target is None:
                db.execute("INSERT INTO maps VALUES (?,?,?)", (key, name, image))
            elif not db.execute("UPDATE maps SET image=? WHERE id=?", (image, target)).rowcount:
                raise ValueError("地图不存在")
            db.execute("DELETE FROM draft WHERE id=?", (key,))
            db.execute("INSERT INTO map_saves VALUES (?)", (key,))

    def rename(self, key, name):
        with closing(self.connection()) as db, db:
            if not db.execute("UPDATE maps SET name=? WHERE id=?", (self.name(name), key)).rowcount:
                raise ValueError("地图不存在")

    def delete(self, key):
        with closing(self.connection()) as db, db:
            db.execute("DELETE FROM maps WHERE id=?", (key,))


class Mapping:
    def __init__(self, drive, lidar, *, background_scans=False):
        self.writer = ThreadPoolExecutor(max_workers=1) if background_scans else None
        self.last_write = None
        self.background_scans = background_scans
        self.pending_scan = None
        self.drive = drive
        self.lidar = lidar
        self.store = MapStore()
        self.owner = None
        self.phase = "idle"
        self.mode = "manual"
        self.explorer = None
        self.reason = ""
        self.grid = None
        self.key = None
        self.frame = None
        self.last_scan = None
        self.braking_since = None
        self.deadline = 0
        self.library_version = 0
        self.speed_cap = DEFAULT_MAP_SPEED

    def restore(self):
        record = self.store.load_draft()
        if record:
            key, data = record
            grid = Grid.from_image(data["image"])
            grid.last_ranges = data.get("ranges")
            self.key, self.mode, self.grid = key, data["mode"], grid
            cap = data.get("speed_cap")
            self.speed_cap = cap if type(cap) is int and cap in MAP_SPEED_LIMITS else DEFAULT_MAP_SPEED
            self.phase = "preview" if data["phase"] == "preview" else "paused"
            self.reason = "草稿已恢复，点继续建图可重新定位"

    def inputs(self, now):
        if not self.drive.online:
            raise ValueError("底盘离线")
        if now - self.lidar.sample_at > 1 or not self.lidar.ranges or not any(self.lidar.ranges):
            raise ValueError("雷达数据中断")
        if self.drive.odom is None or now - self.drive.odom_at > .45:
            raise ValueError("定位丢失")


    def start(self, client, now, resume=False, mode="manual", source=None, at_home=False):
        if self.owner or self.phase == "running":
            raise ValueError("小车正在建图")
        if resume and (not self.grid or self.phase not in ("paused", "preview")):
            raise ValueError("没有可继续的草稿")
        if not resume and self.phase in ("paused", "preview"):
            raise ValueError("请先处理当前建图草稿")
        self.inputs(now)
        mode = self.mode if resume else mode
        explorer = None
        if mode == "auto":
            clearance = int(os.environ.get("ROVER_MAP_CLEARANCE_MM", "200"))
            if not 100 <= clearance <= 1000:
                raise ValueError("车身净空配置超出范围")
            explorer = Explorer(clearance, CELL_MM)
        grid = self.grid if resume else Grid(self.drive.odom)
        if source is not None:
            image = self.store.read(source)["image"]
            grid = Grid.from_image(image)
            grid.last_ranges = image.get("reference")
        if at_home and (not (source or resume) or not grid.home):
            raise ValueError("这张地图没有记录 Home，请从上次停车处继续建图")
        if at_home or source is not None or (resume and (self.frame != self.drive.odom_frame or not grid.matcher.aligned)):
            if not self.drive.settled or self.drive.operator:
                raise ValueError("请等待小车停稳并释放驾驶权")
            if at_home:
                # Keep the paused draft intact until both the scan and reservation succeed.
                grid = copy(grid)
                if not grid.relocalize(self.drive.odom, self.lidar.ranges, self.lidar.mast_bins, at_home=True):
                    raise ValueError("雷达未对齐 Home。请把车放回起点，朝建图开始时的方向停稳后重试")
            elif grid.cells and not grid.relocalize(self.drive.odom, self.lidar.ranges, self.lidar.mast_bins):
                raise ValueError("当前雷达未能对齐草稿。请先保持小车静止再试；若移动过，请靠近地图箭头并朝箭头方向停车")
            if not grid.cells and not at_home:
                grid = Grid(self.drive.odom)
        elif not resume:
            grid.capture_home(self.lidar.ranges, self.lidar.mast_bins)
        error = self.drive.reserve(client)
        if error:
            raise ValueError(error)
        if not resume:
            self.speed_cap = DEFAULT_MAP_SPEED
            self.key = uuid.uuid4().hex
        self.grid = grid
        self.frame = self.drive.odom_frame
        self.next_checkpoint = now
        self.mode, self.explorer = mode, explorer
        self.owner = client
        self.phase = "running"
        self.reason = ""
        self.braking_since = None
        self.last_scan = None
        self.unaligned_since = None
        self.waiting_for_pose = None
        self.awaiting_scan = False
        self.deadline = now + .65
        self.tick(now)

    def set_speed_cap(self, client, key, speed):
        if self.phase != "running" or self.mode != "auto" or client != self.owner or key != self.key:
            raise ValueError("请在当前自动建图界面调整限速")
        if type(speed) is not int or speed not in MAP_SPEED_LIMITS:
            raise ValueError("建图限速无效")
        self.speed_cap = speed

    def keep(self, client, now):
        if self.owner == client and now < self.deadline:
            self.deadline = now + .65
            self.drive.renew(client)

    def stop(self, phase, reason):
        if self.owner is not None:
            self.drive.leave(self.owner)
        self.owner = None
        self.phase = phase
        self.reason = reason
        if self.pending_scan:
            self.pending_scan.cancel()
            self.pending_scan = None
        if self.grid is not None:
            try:
                self.checkpoint()
            except (OSError, sqlite3.Error):
                self.reason = (reason + " " if reason else "") + "草稿暂存在内存，车端存储写入失败"

    def checkpoint(self):
        args = (self.key, self.mode, self.phase, self.grid.snapshot(), self.grid.last_ranges, self.speed_cap)
        if self.writer is None:
            self.store.checkpoint(*args)
            return
        # One writer preserves the order of running, paused and preview snapshots.
        # Capture immutable image/ranges on the loop; SQLite fsync may take seconds.
        self.last_write = self.writer.submit(self.store.checkpoint, *args)
        loop = asyncio.get_running_loop()
        key, phase = self.key, self.phase
        def completed(future):
            if future.exception() is not None:
                loop.call_soon_threadsafe(self.checkpoint_failed, key, phase)
        self.last_write.add_done_callback(completed)
        return self.last_write

    def checkpoint_failed(self, key, phase):
        if key != self.key or phase != self.phase:
            return
        if self.phase == "running":
            self.stop("paused", "车端存储写入失败")
        else:
            self.reason = "草稿暂存在内存，车端存储写入失败"

    def flush(self):
        if self.last_write:
            wait([self.last_write])

    def update_scan(self, now):
        if not self.background_scans:
            if self.last_scan == self.lidar.sample_at:
                return
            self.grid.scan(self.drive.odom, self.lidar.ranges, self.lidar.mast_bins)
            self.last_scan = self.lidar.sample_at
        else:
            if self.pending_scan:
                if now - self.scan_started > .5:
                    raise ValueError("地图更新延迟，停车后可继续建图")
                if not self.pending_scan.done():
                    return
                grid = self.pending_scan.result()
                self.pending_scan = None
                # A point may have been added while this scan was being processed.
                if self.grid.points != (grid.image or {}).get("points", []):
                    grid.image = None
                grid.revision = max(grid.revision, self.grid.revision + int(grid.matcher.aligned))
                self.grid = grid
                self.last_scan = self.scan_started
            if self.last_scan != self.lidar.sample_at:
                self.scan_started = self.lidar.sample_at
                self.pending_scan = asyncio.get_running_loop().run_in_executor(
                    None, self.grid.next_scan, self.drive.odom, tuple(self.lidar.ranges), self.lidar.mast_bins)
        if (self.last_scan is not None and now >= self.next_checkpoint
                and (self.last_write is None or self.last_write.done())):
            self.checkpoint()
            self.next_checkpoint = now + 4

    def tick(self, now):
        if self.phase != "running":
            return
        try:
            if self.deadline <= now or self.drive.operator != self.owner:
                raise ValueError("控制连接中断")
            # A dropped encoder report at 4 Hz can leave a half-second gap.
            # Neutralize immediately, and require a new aligned scan after the gap.
            if (self.explorer and self.drive.online and self.drive.odom is not None
                    and now - self.drive.odom_at > .45):
                if self.waiting_for_pose is None:
                    self.waiting_for_pose = now
                    self.drive.release(self.owner)
                    self.braking_since = now
                    self.explorer.last_pose = None
                    self.awaiting_scan = True
                    if self.pending_scan:
                        self.pending_scan.cancel()
                        self.pending_scan = None
                if now - self.waiting_for_pose < 1.5:
                    self.reason = "等待底盘更新位置，已停车"
                    return
            self.inputs(now)
            if self.waiting_for_pose is not None:
                self.waiting_for_pose = None
                self.recovered_at = now
            if self.frame != self.drive.odom_frame:
                raise ValueError("底盘定位已重置，停稳后点继续建图以重新定位")
            if self.background_scans and not self.drive.operator_ready:
                return
            self.update_scan(now)
            if self.last_scan is None:
                return
            if self.awaiting_scan:
                if self.last_scan < self.recovered_at or not self.drive.settled:
                    return
                self.awaiting_scan = False
            if not self.grid.matcher.aligned:
                self.reason = "正在重新对齐雷达与地图，本帧暂未写入"
                if self.explorer:
                    if self.drive.hold:
                        self.drive.release(self.owner)
                        self.braking_since = now
                    self.explorer.last_pose = None
                if self.unaligned_since is None:
                    self.unaligned_since = now
                elif now - self.unaligned_since > 2:
                    raise ValueError("雷达与地图持续无法对齐，请回到地图箭头处继续建图")
                return
            self.unaligned_since = None
            self.reason = ""
            if self.explorer and self.drive.operator_ready:
                track = self.drive.track_mm if self.drive.calibrated else 0
                cap = min(self.speed_cap, self.drive.speed_limit)
                if not track:
                    cap = min(cap, DEFAULT_MAP_SPEED)
                direction = "wait"
                if now - self.lidar.scan_started_at <= DRIVE_SCAN_MAX_AGE_S:
                    direction = self.explorer.direction(self.grid, self.lidar.ranges, now, self.last_scan, track, cap)
                settings = dict(speed_mm_s=self.explorer.forward_mm_s, turn_mm_s=60, turn="slow", acceleration="smooth",
                                wheel_bias=self.explorer.wheel_bias)
                if direction == "done":
                    self.stop("paused", "已探索当前可达区域。打开房门后可继续探索，也可以结束建图")
                elif self.drive.hold and self.drive.hold != (self.owner, direction):
                    self.drive.release(self.owner)
                    self.braking_since = now
                elif direction == "wait":
                    return
                elif self.drive.hold == (self.owner, direction):
                    self.drive.keep(self.owner, direction, settings)
                else:
                    if self.braking_since is not None:
                        # A settled report must postdate the neutral command and its
                        # transmission window before switching between turn and travel.
                        if not self.drive.settled or self.drive.odom_at < self.braking_since + .12:
                            return
                        self.braking_since = None
                    result = self.drive.press(self.owner, direction, settings)
                    if result != "requested":
                        raise ValueError("底盘无法执行探索动作")
        except (OSError, sqlite3.Error):
            self.stop("paused", "车端存储写入失败")
        except ValueError as exc:
            self.stop("paused", str(exc))

    def save(self, key, name):
        if self.phase != "preview" or key != self.key:
            if self.store.was_saved(key):
                return
            raise ValueError("请先结束当前建图")
        self.flush()
        self.store.save(key, name, self.grid)
        self.clear_draft()
        self.library_version += 1

    def discard(self, key):
        if self.phase != "preview" or not key or key != self.key:
            raise ValueError("请重新打开要丢弃的草稿")
        self.flush()
        self.store.forget(key)
        self.clear_draft()

    def clear_draft(self):
        self.phase = "idle"
        self.reason = ""
        self.grid = self.key = self.frame = self.explorer = None
