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
        hits = set()
        for index, mm in enumerate(ranges):
            if 100 <= mm <= 8000:
                angle = pose[2] - math.radians(index * 2)
                hits.add((round(x + math.cos(angle) * mm / CELL_MM),
                          round(y + math.sin(angle) * mm / CELL_MM)))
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
        for cell in free - hits:
            self.cells[cell] = max(-4, self.cells.get(cell, 0) - 1)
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

    def save(self, key, name, grid):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请输入地图名称")
        with closing(self.connection()) as db, db:
            db.execute("INSERT INTO maps VALUES (?,?,?)", (key, name.strip(), json.dumps(grid.snapshot())))


class Mapping:
    def __init__(self, drive, lidar):
        self.drive = drive
        self.lidar = lidar
        self.store = MapStore()
        self.owner = None
        self.phase = "idle"
        self.mode = "manual"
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

    def start(self, client, now, resume=False):
        if self.owner or self.phase == "running":
            raise ValueError("小车正在建图")
        if resume and (not self.grid or self.phase not in ("paused", "preview")):
            raise ValueError("没有可继续的草稿")
        if not resume and self.phase in ("paused", "preview"):
            raise ValueError("请先继续或保存当前草稿")
        self.inputs(now)
        error = self.drive.reserve(client)
        if error:
            raise ValueError(error)
        if not resume:
            self.grid = Grid(self.drive.odom)
            self.key = uuid.uuid4().hex
            self.frame = self.drive.odom_frame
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
        except ValueError as exc:
            self.stop("paused", str(exc))

    def save(self, key, name):
        if self.phase != "preview" or key != self.key:
            raise ValueError("请先结束当前建图")
        self.store.save(key, name, self.grid)
        self.phase = "idle"
        self.grid = self.key = self.frame = None
        self.library_version += 1
