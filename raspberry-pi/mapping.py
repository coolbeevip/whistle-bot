# SPDX-License-Identifier: Apache-2.0
from contextlib import closing
import base64
import json
import math
import os
import sqlite3
import struct
import uuid
import zlib
from pathlib import Path

from exploration import Explorer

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
        self.pose = (0, 0, pose[2])
        self.cells = {}
        self.bounds = (0, 0, 0, 0)
        self.image = None
        self.revision = 0

    def scan(self, pose, ranges):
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
        free = set()
        for end in hits:
            free.update(ray_cells(*start, *end))
        min_x, max_x = min(cx for cx, _ in hits), max(cx for cx, _ in hits)
        min_y, max_y = min(cy for _, cy in hits), max(cy for _, cy in hits)
        for cy in range(min_y, max_y + 1):
            for cx in range(min_x, max_x + 1):
                dx, dy = cx - x, cy - y
                bearing = (math.degrees(pose[2] - math.atan2(dy, dx)) / 2) % 180
                index = int(bearing) % 180
                observed = min(ranges[index], ranges[(index+1) % 180])
                if observed >= 100 and (dx*dx + dy*dy)*CELL_MM**2 < observed**2:
                    free.add((cx, cy))
        for cell in free - hits:
            previous = self.cells.get(cell, 0)
            if previous > 0:
                dx, dy = cell[0] - x, cell[1] - y
                index = int((math.degrees(pose[2] - math.atan2(dy, dx)) / 2) % 180) % 180
                if min(ranges[index], ranges[(index+1) % 180]) < (math.hypot(dx, dy) + 1) * CELL_MM:
                    continue
            self.cells[cell] = max(-4, previous - 3)
        for cell in hits:
            self.cells[cell] = min(8, max(0, self.cells.get(cell, 0)) + 3)
        self.bounds = left, bottom, right, top
        self.pose = x, y, pose[2]
        self.image = None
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
                              cell_mm=CELL_MM, pose=self.pose, png=base64.b64encode(png).decode())
        return self.image


class MapStore:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.environ.get("ROVER_MAPS", Path.home() / ".local/share/whistle-rover/maps"))

    def connection(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.directory / "maps.sqlite", timeout=0)
        db.execute("CREATE TABLE IF NOT EXISTS maps (id TEXT PRIMARY KEY, name TEXT NOT NULL, image TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS map_saves (draft_id TEXT PRIMARY KEY)")
        return db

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
            image = json.dumps(grid.snapshot())
            if target is None:
                db.execute("INSERT INTO maps VALUES (?,?,?)", (key, name, image))
            elif not db.execute("UPDATE maps SET image=? WHERE id=?", (image, target)).rowcount:
                raise ValueError("地图不存在")
            db.execute("INSERT INTO map_saves VALUES (?)", (key,))

    def rename(self, key, name):
        with closing(self.connection()) as db, db:
            if not db.execute("UPDATE maps SET name=? WHERE id=?", (self.name(name), key)).rowcount:
                raise ValueError("地图不存在")

    def delete(self, key):
        with closing(self.connection()) as db, db:
            db.execute("DELETE FROM maps WHERE id=?", (key,))


class Mapping:
    def __init__(self, drive, lidar):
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
        self.deadline = 0
        self.library_version = 0

    def inputs(self, now):
        if not self.drive.online:
            raise ValueError("底盘离线")
        if now - self.lidar.sample_at > 1 or not self.lidar.ranges or not any(self.lidar.ranges):
            raise ValueError("雷达数据中断")
        if self.drive.odom is None or now - self.drive.odom_at > .45:
            raise ValueError("定位丢失")
        if self.grid and self.frame != self.drive.odom_frame:
            raise ValueError("定位坐标系已改变")

    def start(self, client, now, resume=False, mode="manual"):
        if self.owner or self.phase == "running":
            raise ValueError("小车正在建图")
        if resume and (not self.grid or self.phase not in ("paused", "preview")):
            raise ValueError("没有可继续的草稿")
        if not resume and self.phase in ("paused", "preview"):
            raise ValueError("请先继续或保存当前草稿")
        self.inputs(now)
        mode = self.mode if resume else mode
        explorer = None
        if mode == "auto":
            clearance = int(os.environ.get("ROVER_MAP_CLEARANCE_MM", "200"))
            if not 100 <= clearance <= 1000:
                raise ValueError("车身净空配置超出范围")
            explorer = Explorer(clearance, CELL_MM)
        error = self.drive.reserve(client)
        if error:
            raise ValueError(error)
        if not resume:
            self.grid = Grid(self.drive.odom)
            self.key = uuid.uuid4().hex
            self.frame = self.drive.odom_frame
        self.mode, self.explorer = mode, explorer
        self.owner = client
        self.phase = "running"
        self.reason = ""
        self.last_scan = None
        self.deadline = now + .65
        self.tick(now)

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

    def tick(self, now):
        if self.phase != "running":
            return
        try:
            if self.deadline <= now or self.drive.operator != self.owner:
                raise ValueError("控制连接中断")
            self.inputs(now)
            if self.last_scan != self.lidar.sample_at:
                self.grid.scan(self.drive.odom, self.lidar.ranges)
                self.last_scan = self.lidar.sample_at
            if self.explorer and self.drive.operator_ready:
                direction = self.explorer.direction(self.grid, self.lidar.ranges, now)
                if direction == "done":
                    self.stop("preview", "")
                elif direction == "wait":
                    self.drive.release(self.owner)
                elif self.drive.hold == (self.owner, direction):
                    self.drive.keep(self.owner, direction)
                else:
                    self.drive.release(self.owner)
                    settings = dict(speed_mm_s=100, turn_mm_s=60, turn="slow", acceleration="smooth")
                    result = self.drive.press(self.owner, direction, settings)
                    if result != "requested":
                        raise ValueError("底盘无法执行探索动作")
        except ValueError as exc:
            self.stop("paused", str(exc))

    def save(self, key, name):
        if self.phase != "preview" or key != self.key:
            if self.store.was_saved(key):
                return
            raise ValueError("请先结束当前建图")
        self.store.save(key, name, self.grid)
        self.phase = "idle"
        self.grid = self.key = self.frame = None
        self.library_version += 1
