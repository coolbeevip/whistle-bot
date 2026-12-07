# SPDX-License-Identifier: Apache-2.0
"""Navigate on an immutable saved map. Map positions are in cells, angles in radians."""

import asyncio
from collections import deque
from copy import copy
import heapq
import math
import sqlite3

import numpy as np

from lidar import DRIVE_LOOKAHEAD_S, DRIVE_SCAN_MAX_AGE_S
from mapping import CELL_MM, SCAN_ODOM_MAX_SKEW_S, Grid, ray_cells
from scan_matching import BEAMS, Keyframe, rotate

SPEED = 100
TURN_SPEED = 65
SETTINGS = dict(turn="slow", speed_mm_s=SPEED, turn_mm_s=TURN_SPEED, acceleration="smooth")
FRONT_MM, REAR_MM, HALF_WIDTH_MM = 50, 170, 70
LIDAR_AHEAD_OF_AXLE_MM = 100
EDGE_CLEARANCE_MM = 30
AXLE_RADIUS_MM = math.hypot(
    max(FRONT_MM + LIDAR_AHEAD_OF_AXLE_MM, REAR_MM - LIDAR_AHEAD_OF_AXLE_MM), HALF_WIDTH_MM
)
BODY_RADIUS_MM = math.hypot(max(FRONT_MM, REAR_MM), HALF_WIDTH_MM)
ARRIVAL_CELLS = 1.6
LIVE_CLEARANCE = (BODY_RADIUS_MM + EDGE_CLEARANCE_MM) / CELL_MM
LOOKAHEAD_MM = 1500


def turn_block_reason(lidar, now, forward_speed=0, track_mm=0):
    """Check the turning circle around the drive axle in the current laser frame."""
    if lidar.sectors is None or now - lidar.scan_started_at > DRIVE_SCAN_MAX_AGE_S:
        return "防碰撞：等待新的雷达扫描"
    if lidar.ranges is None or len(lidar.ranges) != len(BEAMS) or None in lidar.sectors.values():
        return "防碰撞：转向范围缺少雷达测距"
    ranges = np.asarray(lidar.ranges)
    travel = forward_speed * DRIVE_LOOKAHEAD_S
    # Both wheels advance at up to forward_speed. Angular speed is bounded by
    # forward_speed / track_mm. Integrate that bound over the braking horizon.
    if travel and track_mm <= 0:
        return "防碰撞：转向轮距未知"
    angle = travel / track_mm if travel else 0
    sideways = min(travel, travel * angle / 2)
    backwards = travel if angle > math.pi / 2 else 0
    blocked = "防碰撞：转向时车身外缘净空不足 3 厘米，有障碍物"
    # The sector readings retain submillimetre raw minima. A close observation
    # missing from the polar data cannot safely be assigned a bearing.
    reach = LIDAR_AHEAD_OF_AXLE_MM + AXLE_RADIUS_MM + EDGE_CLEARANCE_MM + travel
    for index, sector in enumerate(("front", "right", "rear", "left")):
        raw = lidar.sectors[sector]
        bins = ranges[(index * 45 + np.arange(-23, 24)) % 180]
        valid_sector = bins[(bins >= 100) & (bins <= 8000)]
        if not len(valid_sector):
            return "防碰撞：转向范围缺少雷达测距"
        if raw <= reach and valid_sector.min() > raw + 0.5:
            return blocked
    valid = (ranges >= 100) & (ranges <= 8000)
    mm = ranges[valid]
    x, y = (BEAMS[valid] * mm[:, None]).T
    x = x + LIDAR_AHEAD_OF_AXLE_MM
    dx = np.maximum(np.maximum(-backwards - x, x - travel), 0)
    dy = np.maximum(np.abs(y) - sideways, 0)
    # Each rounded range stands for a 2-degree bin; cover both edges.
    uncertainty = 0.5 + 2 * mm * math.sin(math.radians(0.5))
    if np.any(np.hypot(dx, dy) <= AXLE_RADIUS_MM + EDGE_CLEARANCE_MM + uncertainty):
        return blocked
    return ""


def cell(pose):
    return round(pose[0]), round(pose[1])


def advance(pose, old_raw, raw):
    dx, dy = rotate(np.subtract(raw[:2], old_raw[:2]), pose[2] - old_raw[2]) / CELL_MM
    return (pose[0] + dx, pose[1] + dy, pose[2] + math.remainder(raw[2] - old_raw[2], math.tau))


class FloorMap:
    def __init__(self, image):
        pixels = Grid.image_pixels(image)
        self.left, self.top = image["left"], image["top"]
        self.h, self.w = pixels.shape
        free = pixels == 240
        minimum = math.ceil(LIVE_CLEARANCE)
        radius = 8
        padded = np.pad(free, radius)
        envelope = free.copy()
        self.margin = np.zeros_like(pixels)
        for ring in range(1, radius + 1):
            for dy in range(-ring, ring + 1):
                for dx in range(-ring, ring + 1):
                    if (ring - 1) ** 2 <= dx * dx + dy * dy < ring**2:
                        envelope &= padded[
                            radius + dy : radius + dy + self.h, radius + dx : radius + dx + self.w
                        ]
            self.margin[envelope] = ring
        self.minimum = minimum
        self.clear = self.margin >= minimum
        # Endpoint likelihood over a few cells accommodates raster quantisation.
        walls = pixels == 45
        self.field = walls.astype(np.float32)
        for weight in (0.88, 0.62, 0.36, 0.18, 0.08):
            p = np.pad(walls, 1)
            walls = np.logical_or.reduce(
                [p[y : y + self.h, x : x + self.w] for y, x in ((1, 1), (1, 0), (1, 2), (0, 1), (2, 1))]
            )
            self.field = np.maximum(self.field, walls * weight).astype(np.float32)
        self.image = image

    def safe(self, x, y, margin=None):
        col, row = x - self.left, self.top - y
        return (
            0 <= row < self.h
            and 0 <= col < self.w
            and self.margin[row, col] >= (self.minimum if margin is None else margin)
        )

    def segment(self, start, end, margin=None):
        previous = start
        for x, y in (*ray_cells(*start, *end), end):
            if not (
                self.safe(x, y, margin)
                and self.safe(previous[0], y, margin)
                and self.safe(x, previous[1], margin)
            ):
                return False
            previous = x, y
        return True

    def live_hits(self, pose, ranges, mast):
        """Return nearby laser endpoints inside previously mapped free space."""
        mm = np.asarray(ranges)
        valid = (mm >= 100) & (mm <= LOOKAHEAD_MM)
        valid[list(mast)] = False
        points = rotate((BEAMS * mm[:, None])[valid], pose[2]) / CELL_MM + pose[:2]
        return {
            (int(x), int(y))
            for x, y in np.rint(points).astype(int)
            if self.safe(x, y, 1) and self.field[self.top - y, x - self.left] < 0.62
        }

    def with_obstacles(self, hits):
        layer = copy(self)
        layer.margin = self.margin.copy()
        # The live guard also checks side clearance during turns. Leave room
        # for that sweep and for rounding a laser endpoint to a grid cell.
        extra = math.ceil(LIVE_CLEARANCE) + 1 - self.minimum
        radius = 8 + extra
        offsets = np.arange(-radius, radius + 1)
        kernel = np.clip(np.floor(np.hypot(offsets[:, None], offsets)) - extra, 0, 8).astype(np.uint8)
        for x, y in hits:
            row, col = self.top - y, x - self.left
            r0, c0 = max(0, row - radius), max(0, col - radius)
            r1, c1 = min(self.h, row + radius + 1), min(self.w, col + radius + 1)
            kr, kc = r0 - row + radius, c0 - col + radius
            patch = layer.margin[r0:r1, c0:c1]
            np.minimum(patch, kernel[kr : kr + r1 - r0, kc : kc + c1 - c0], out=patch)
        return layer

    def route(self, start, goal):
        if not self.safe(*goal):
            raise ValueError("目标处净空不足，请点选离墙和未知区域更远的空地")
        if not self.safe(*start):
            raise ValueError("当前位置在地图上的车身净空不足")
        # On a short, clear approach the next wider envelope can add tiny
        # doglegs at grid boundaries that each require a physical pivot.
        if math.dist(start, goal) <= 10 and self.segment(start, goal, self.minimum + 1):
            self.planned_margin = self.minimum + 1
            return [goal]
        # Prefer a route with enough space to rotate and brake. Use a narrower
        # corridor only if the larger footprint cannot reach the selected point.
        for margin in range(8, self.minimum - 1, -1):
            if self.safe(*start, margin) and self.safe(*goal, margin):
                path = self.find_path(start, goal, margin)
                if path:
                    self.planned_margin = margin
                    return path
        raise ValueError("目标与小车之间没有可通行的路径")

    def find_path(self, start, goal, margin):
        if self.segment(start, goal, margin):
            return [goal]
        queue = [(math.dist(start, goal), 0, start)]
        costs, previous = {start: 0}, {}
        while queue:
            _, cost, point = heapq.heappop(queue)
            if cost != costs[point]:
                continue
            if point == goal:
                break
            x, y = point
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, 1), (1, -1), (-1, -1)):
                step = x + dx, y + dy
                new = cost + (math.sqrt(2) if dx and dy else 1)
                if (
                    new < costs.get(step, math.inf)
                    and self.safe(*step, margin)
                    and (not dx or not dy or self.safe(x + dx, y, margin) and self.safe(x, y + dy, margin))
                ):
                    costs[step], previous[step] = new, point
                    heapq.heappush(queue, (new + math.dist(step, goal), new, step))
        else:
            return None
        path = [goal]
        while path[-1] != start:
            path.append(previous[path[-1]])
        path.reverse()
        turns, anchor = [], 0
        for i in range(2, len(path)):
            if not self.segment(path[anchor], path[i], margin):
                turns.append(path[i - 1])
                anchor = i - 1
        return turns + [goal]

    @staticmethod
    def beams(ranges, mast):
        mm = np.asarray(ranges)
        valid = (mm >= 100) & (mm <= 8000)
        valid[list(mast)] = False
        if sum(valid) < 40 or sum(valid.reshape(4, 45).sum(axis=1) >= 6) < 3:
            raise ValueError("雷达有效回波不足，无法定位")
        return (BEAMS * mm[:, None])[valid] / CELL_MM

    def scores(self, xs, ys, yaw, beams):
        rays = rotate(beams, yaw)
        cols = np.rint(xs[:, None] - self.left + rays[:, 0]).astype(int)
        rows = np.rint(self.top - ys[:, None] - rays[:, 1]).astype(int)
        inside = (cols >= 0) & (cols < self.w) & (rows >= 0) & (rows < self.h)
        return (inside * self.field[rows.clip(0, self.h - 1), cols.clip(0, self.w - 1)]).mean(axis=1)

    def refine(self, pose, beams, offsets, degrees):
        x, y, yaw = pose
        dx, dy = np.meshgrid(offsets, offsets)
        xs, ys = x + dx.ravel(), y + dy.ravel()
        best = (-1, pose)
        for d in degrees:
            angle = yaw + math.radians(d)
            scores = self.scores(xs, ys, angle, beams)
            i = scores.argmax()
            if scores[i] > best[0]:
                best = float(scores[i]), (float(xs[i]), float(ys[i]), angle)
        return best

    def home_pose(self, ranges, mast):
        home = self.image.get("home")
        if not home:
            return None
        reference = np.asarray(home["ranges"])
        current = np.array(ranges)
        current[list(mast)] = 0
        # A carried car can face any direction at Home. Compare all cyclic
        # shifts, then verify the best heading against the saved laser sweep.
        bins = np.arange(len(current))
        shifted = current[(bins[:, None] + bins) % len(current)]
        valid = (shifted >= 100) & (reference >= 100)
        support = (valid & (np.abs(shifted - reference) < 150)).sum(axis=1)
        scores = np.where(valid.sum(axis=1) >= 40, support / valid.sum(axis=1).clip(1), 0)
        k = int(scores.argmax())
        angle = math.tau / len(current)
        apart = np.minimum((bins - k) % len(current), (k - bins) % len(current)) >= 12
        if scores[k] < 0.72 or scores[k] - scores[apart].max() < 0.10:
            return None
        x, y, yaw = home["pose"]
        frame = Keyframe((x * CELL_MM, y * CELL_MM, yaw), BEAMS * reference[:, None], reference >= 100)
        if frame.observable():
            rays = shifted[k]
            pose = frame.relocalize((BEAMS * rays[:, None])[rays >= 100])
            if pose is not None:
                return pose[0] / CELL_MM, pose[1] / CELL_MM, math.remainder(pose[2] + k * angle, math.tau)
        return None

    def locate(self, ranges, mast, hint=None):
        beams = self.beams(ranges, mast)
        home = self.home_pose(ranges, mast)
        if home is not None:
            return home
        if hint is not None:
            score, pose = self.refine(hint, beams, (0, -1, 1), (0, -3, 3))
            if score >= 0.80 and self.safe(*cell(pose)):
                return pose
        # A stored measured sweep also validates free sightlines at the saved anchors.
        grid = Grid.from_image(self.image)
        grid.last_ranges = self.image.get("reference")
        for at_home in (False, True):
            if at_home and not grid.home:
                continue
            if grid.relocalize((0, 0, 0), ranges, mast, at_home=at_home):
                x, y, yaw = grid.matcher.pose
                pose = x / CELL_MM, y / CELL_MM, yaw
                if self.scores(np.array([pose[0]]), np.array([pose[1]]), yaw, beams)[0] >= 0.60:
                    return pose
        rows, cols = np.where(self.clear[::4, ::4])
        xs, ys = self.left + 4 * cols, self.top - 4 * rows
        candidates = []
        for deg in range(-180, 180, 10):
            yaw = math.radians(deg)
            for begin in range(0, len(xs), 512):
                xx, yy = xs[begin : begin + 512], ys[begin : begin + 512]
                scores = self.scores(xx, yy, yaw, beams[::4])
                for i in np.argsort(scores)[-4:]:
                    candidates.append((float(scores[i]), (xx[i], yy[i], yaw)))
        fits = []
        for _, seed in sorted(candidates, reverse=True):
            if any(
                math.dist(seed[:2], p[:2]) < 6 and abs(math.remainder(seed[2] - p[2], math.tau)) < 0.23
                for _, p in fits
            ):
                continue
            score, p = self.refine(seed, beams[::2], (-2, 0, 2), (-5, 0, 5))
            fits.append(self.refine(p, beams, (-0.75, 0, 0.75), (-2, 0, 2)))
            if len(fits) == 14:
                break
        fits.sort(reverse=True)
        if fits and fits[0][0] >= 0.76:
            score, pose = fits[0]
            if all(
                score - other >= 0.07
                or (math.dist(pose[:2], p[:2]) < 5 and abs(math.remainder(pose[2] - p[2], math.tau)) < 0.18)
                for other, p in fits[1:]
            ):
                return pose
        raise ValueError("无法唯一确定车位，请将小车放回 Home 或地图箭头处，朝原方向重试")


class SavedMapPosition:
    """Read-only localization while a client is viewing a saved map."""

    def __init__(self, store, key):
        self.store, self.key = store, key
        self.floor = self.task = self.pose = self.reference = None
        self.scan_at = self.next_try = 0.0
        self.message = "正在定位小车"

    def close(self):
        if self.task:
            self.task.cancel()
            self.task = None

    def locate(self, ranges, mast):
        if self.floor is None:
            self.floor = FloorMap(self.store.read(self.key)["image"])
        return self.floor.locate(ranges, mast)

    def consistent(self, ranges, mast):
        if self.reference is None:
            return False
        a, b = np.asarray(ranges), np.asarray(self.reference)
        valid = (a >= 100) & (b >= 100) & (a <= 8000) & (b <= 8000)
        valid[list(mast)] = False
        matches = valid & (np.abs(a - b) < 120)
        return (
            matches.sum() >= max(40, 0.72 * valid.sum())
            and (matches.reshape(4, 45).sum(axis=1) >= 6).sum() >= 3
        )

    def update(self, drive, lidar, now, busy):
        if (
            busy
            or not drive.online
            or not drive.settled
            or not lidar.ranges
            or now - lidar.sample_at > 0.35
        ):
            self.pose = self.reference = None
            self.scan_at = now
            self.message = "等待小车停稳和实时雷达"
            # A result computed before motion or a sensor outage is obsolete.
        elif lidar.scan_started_at > self.scan_at:
            if self.reference is not None and not self.consistent(lidar.ranges, lidar.mast_bins):
                self.pose = self.reference = None
                self.message = "车位待确认，正在重新定位"
            if self.task and self.task.done():
                try:
                    candidate = self.task.result()
                    if self.reference is not None:
                        self.pose = candidate
                        home = self.floor.image.get("home")
                        at_home = home and math.dist(candidate[:2], home["pose"][:2]) * CELL_MM <= 150
                        self.message = "已定位 · Home 起点" if at_home else "已定位"
                except (ValueError, OSError, sqlite3.Error) as exc:
                    self.message = str(exc)
                    self.reference = None
                    self.next_try = now + 3
                finally:
                    self.task = None
            if self.pose is None and self.task is None and now >= self.next_try:
                self.reference = tuple(lidar.ranges)
                self.scan_at = lidar.sample_at
                self.task = asyncio.create_task(
                    asyncio.to_thread(self.locate, self.reference, lidar.mast_bins)
                )
            elif self.pose is not None:
                self.scan_at = lidar.sample_at
        return dict(id=self.key, pose=self.pose, message=self.message)


class Navigator:
    def __init__(self, drive, lidar, store):
        self.drive, self.lidar, self.store = drive, lidar, store
        self.owner = self.map_id = self.pose = self.goal = None
        self.path = []
        self.phase, self.message = "idle", ""
        self.sequence = 0
        self.worker = self.last_fix = None

    def snapshot(self, client):
        return dict(
            sequence=self.sequence,
            active=self.owner is not None,
            owner=self.owner == client,
            id=self.map_id,
            phase=self.phase,
            message=self.message,
            pose=self.pose,
            target=self.goal,
            path=self.path,
        )

    def stop(self, message, phase="stopped"):
        self.drive.leave(self.owner)
        self.owner, self.phase, self.message = None, phase, message
        if self.worker:
            self.worker.cancel()
            self.worker = None

    def keep(self, client, now):
        if client == self.owner and now < self.deadline:
            self.deadline = now + 0.8

    def start(self, client, key, goal, now, hint=None):
        if self.owner or not self.drive.online or not self.drive.settled:
            raise ValueError("请等待小车停稳并释放驾驶权")
        if (
            self.drive.odom is None
            or now - self.drive.odom_at > 0.55
            or not self.lidar.ranges
            or now - self.lidar.sample_at > 0.35
        ):
            raise ValueError("请等待实时雷达和车轮里程计")
        if any(type(v) is not int for v in goal):
            raise ValueError("无效的地图坐标")
        error = self.drive.reserve(client)
        if error:
            raise ValueError(error)
        self.sequence += 1
        self.owner, self.map_id, self.goal = client, key, goal
        self.frame, self.raw = self.drive.odom_frame, tuple(self.drive.odom)
        self.path, self.pose, self.direction = [], None, None
        self.obstacles = set()
        self.detour_stops = deque(maxlen=3)
        self.braking_at = None
        self.turn_until = self.turn_brake = None
        self.scans = deque(maxlen=12)
        self.last_odom_check = None
        self.recovery_at = self.recovery_origin = None
        self.confirm_after = None
        self.phase, self.message = "planning", "正在定位并规划路径"
        self.deadline = now + 0.8
        if hint is None and self.last_fix and self.last_fix[:2] == (key, self.frame):
            hint = advance(self.last_fix[2], self.last_fix[3], self.raw)
        self.worker = asyncio.create_task(
            asyncio.to_thread(self.prepare, key, goal, tuple(self.lidar.ranges), hint)
        )

    def prepare(self, key, goal, ranges, hint, obstacles=()):
        floor = FloorMap(self.store.read(key)["image"])
        if not floor.safe(*goal):
            raise ValueError("目标处净空不足，请点选离墙和未知区域更远的空地")
        pose = floor.locate(ranges, self.lidar.mast_bins, hint)
        return self.plan(floor, pose, goal, obstacles)

    @staticmethod
    def plan(floor, pose, goal, obstacles):
        route_map = floor.with_obstacles(obstacles) if obstacles else floor
        if obstacles and not route_map.safe(*cell(pose)):
            raise ValueError("障碍物离车身太近，没有足够空间绕行")
        try:
            path = route_map.route(cell(pose), goal)
        except ValueError as exc:
            if obstacles:
                raise ValueError("障碍物挡住通路，未找到净空足够的绕行路线") from exc
            raise
        return floor, route_map, pose, path

    def path_blocked(self, hits):
        start = np.asarray(self.pose[:2])
        leg = np.asarray(self.path[0]) - start
        length = np.linalg.norm(leg)
        if not hits or length < 0.01:
            return False
        unit = leg / length
        offsets = np.asarray(list(hits)) - start
        along = offsets @ unit
        nearest = offsets - np.clip(along, 0, length)[:, None] * unit
        return bool(np.any((along > 0) & (np.linalg.norm(nearest, axis=1) <= LIVE_CLEARANCE)))

    def brake_for_detour(self, now):
        self.drive.release(self.owner)
        self.direction = self.turn_until = self.turn_brake = self.braking_at = None
        self.detour_stops.append(self.pose[:2])
        if len(self.detour_stops) == 3 and all(math.dist(self.pose[:2], p) < 3 for p in self.detour_stops):
            self.stop("障碍物附近无法安全继续绕行，已停车")
            return
        self.detour_at = now
        self.phase, self.message = "detour", "前方有障碍物，已停车规划绕行"

    def tracking_scan(self, now):
        lidar, drive = self.lidar, self.drive
        if not self.scans or self.scans[-1][0] != lidar.sample_at:
            self.scans.append(
                (lidar.sample_at, (lidar.scan_started_at + lidar.sample_at) / 2, lidar.ranges)
            )
        if drive.settled and self.direction is None:
            scan = self.scans[-1]
        else:
            if self.last_odom_check == drive.odom_at:
                return None
            scan = min(self.scans, key=lambda item: abs(item[1] - drive.odom_at))
            if abs(scan[1] - drive.odom_at) > SCAN_ODOM_MAX_SKEW_S:
                return None
        if scan[0] <= self.last_scan or now - self.checked < 0.12:
            return None
        self.last_scan, self.last_odom_check = scan[0], drive.odom_at
        return scan[2]

    def recover(self, now):
        self.drive.release(self.owner)
        self.direction = self.turn_until = self.turn_brake = None
        if self.recovery_at is not None:
            self.stop("停稳复核后雷达仍与地图不符，请重新定位")
            return
        self.recovery_at = now
        self.phase, self.message = "recovering", "已停车，正在重新对齐雷达与地图"

    def tick(self, now):
        if not self.owner:
            return
        d = self.drive
        if (
            now >= self.deadline
            or not d.online
            or d.operator != self.owner
            or d.odom is None
            or d.odom_frame != self.frame
            or now - d.odom_at > 0.8
            or not self.lidar.ranges
            or now - self.lidar.sample_at > 0.35
            or d.operator_fault
        ):
            self.stop(d.operator_fault or "控制连接、定位或传感器中断，已停车")
            return
        d.renew(self.owner)
        if self.phase == "recovering" and not self.worker:
            if now - self.recovery_at > 3:
                self.stop("小车未能停稳复核定位")
                return
            if (
                not d.settled
                or d.odom_at <= self.recovery_at
                or self.lidar.scan_started_at <= self.recovery_at
            ):
                return
            self.recovery_origin = advance(self.pose, self.raw, d.odom)
            self.raw = tuple(d.odom)
            self.worker = asyncio.create_task(
                asyncio.to_thread(
                    self.prepare,
                    self.map_id,
                    self.goal,
                    tuple(self.lidar.ranges),
                    self.recovery_origin,
                    frozenset(self.obstacles),
                )
            )
        if self.worker:
            if not self.worker.done():
                return
            worker, self.worker = self.worker, None
            try:
                self.floor, self.route_map, self.pose, self.path = worker.result()
            except ValueError as exc:
                self.stop(str(exc))
                return
            if (
                self.phase == "recovering"
                and self.recovery_origin
                and (
                    math.dist(self.pose[:2], self.recovery_origin[:2]) > 5
                    or abs(math.remainder(self.pose[2] - self.recovery_origin[2], math.tau))
                    > math.radians(45)
                )
            ):
                self.stop("重新定位与停车位置相差过大，请核对小车位置")
                return
            self.phase, self.message = "localizing", "正在复核当前车位"
            self.confirm_after = self.lidar.sample_at
            self.checked, self.last_scan = now - 0.12, self.confirm_after
            self.last_verified = now
            self.scans.clear()
            self.progress_at, self.best_error = now, math.inf
            self.previous_direction = None
        if (
            math.dist(self.raw[:2], d.odom[:2]) > 200
            or abs(math.remainder(d.odom[2] - self.raw[2], math.tau)) > 0.75
        ):
            self.stop("里程计位置发生跳变，已停车")
            return
        self.pose = advance(self.pose, self.raw, d.odom)
        self.raw = tuple(d.odom)
        if self.phase == "detour" and (
            not d.settled or d.odom_at <= self.detour_at or self.lidar.scan_started_at <= self.detour_at
        ):
            if now - self.detour_at > 3:
                self.stop("绕行前未能确认停稳，已停车")
            return
        # Compare against the immutable map throughout travel, including after braking.
        if self.phase == "localizing" and self.lidar.sample_at <= self.confirm_after:
            return
        scan = self.tracking_scan(now)
        if scan is not None:
            beams = self.floor.beams(scan, self.lidar.mast_bins)
            score = self.floor.scores(
                np.array([self.pose[0]]), np.array([self.pose[1]]), self.pose[2], beams
            )[0]
            if score < 0.88:
                fit, p = self.floor.refine(self.pose, beams, (0, -0.6, 0.6), (0, -2, 2))
                if fit < (0.66 if self.phase == "localizing" else 0.58):
                    self.recover(now)
                    return
                if fit > score + 0.04:
                    self.pose = p
            self.checked = now
            self.last_verified = now
            self.last_fix = (self.map_id, self.frame, self.pose, self.raw)
            if (
                self.recovery_origin is not None
                and now - self.recovery_at > 4
                and math.dist(self.pose[:2], self.recovery_origin[:2]) > 4
            ):
                self.recovery_at = self.recovery_origin = None
            hits = self.floor.live_hits(self.pose, scan, self.lidar.mast_bins)
            if self.phase == "detour":
                if self.path_blocked(hits):
                    self.obstacles.update(hits)
                    self.worker = asyncio.create_task(
                        asyncio.to_thread(
                            self.plan, self.floor, self.pose, self.goal, frozenset(self.obstacles)
                        )
                    )
                    return
            elif self.path_blocked(hits):
                self.brake_for_detour(now)
                return
            self.phase, self.message = "moving", "正在绕行前往目标" if self.obstacles else "正在前往目标"
        if now - self.last_verified > 0.8:
            self.recover(now)
            return
        if self.phase in ("localizing", "detour"):
            return
        if self.turn_brake is not None:
            if not d.settled or d.odom_at <= self.turn_brake or self.last_scan <= self.turn_brake:
                return
            self.turn_brake = None
        if not d.operator_ready:
            if now - self.progress_at > 3:
                self.stop("底盘未就绪")
            return
        if self.direction and d.hold != (self.owner, self.direction):
            self.stop("底盘驱动已中断")
            return
        x, y, yaw = self.pose
        dest = self.path[0]
        distance = math.hypot(dest[0] - x, dest[1] - y)
        last_leg = len(self.path) == 1
        if distance <= ARRIVAL_CELLS and (
            last_leg or self.route_map.segment(cell(self.pose), self.path[1], self.route_map.planned_margin)
        ):
            d.release(self.owner)
            self.direction = None
            if self.braking_at is None:
                self.braking_at = now
            if not d.settled or d.odom_at <= self.braking_at or now - d.odom_at > 0.45:
                return
            if last_leg:
                self.path = []
                self.stop("已到达目标", "arrived")
                return
            self.path.pop(0)
            self.braking_at = None
            self.best_error, self.progress_at = math.inf, now
            return
        self.braking_at = None
        if not self.route_map.segment(cell(self.pose), dest):
            self.stop("已偏离可通行路径，请重新选点")
            return
        error = math.remainder(math.atan2(dest[1] - y, dest[0] - x) - yaw, math.tau)
        # A short approach can already intersect the arrival disk even when
        # its heading differs from the bearing to the exact centre.
        tolerance = max(0.10, math.asin(min(0.40, 0.85 * ARRIVAL_CELLS / max(distance, 1))))
        along = distance * math.cos(error)
        projected = cell((x + along * math.cos(yaw), y + along * math.sin(yaw)))
        if not self.route_map.segment(cell(self.pose), projected):
            tolerance = 0.10
        turning = abs(error) > (tolerance * 0.65 if self.direction in ("left", "right") else tolerance)
        # Correct moderate bearing errors while advancing. Use the same drive
        # lease and wheel-speed stream as a straight leg, including on approach.
        steering = d.calibrated and d.track_mm > 0 and abs(error) <= 0.78
        ahead = min(distance, 2.5)
        if steering:
            steering = self.route_map.segment(
                cell(self.pose), cell((x + ahead * math.cos(yaw), y + ahead * math.sin(yaw)))
            )
        if steering:
            turning = False
        direction = ("left" if error > 0 else "right") if turning else "forward"
        if self.turn_until == math.inf and getattr(d, "acknowledged", None) is d.hold:
            self.turn_until = now + self.turn_duration
        if self.turn_until is not None and (now >= self.turn_until or self.direction != direction):
            d.release(self.owner)
            self.direction = self.turn_until = None
            self.turn_brake = now
            return
        if turning:
            reason = turn_block_reason(self.lidar, now)
        else:
            reason = self.lidar.drive_block_reason(direction, SPEED, now)
            if not reason and steering:
                reason = turn_block_reason(self.lidar, now, SPEED, d.track_mm)
        if reason:
            # A new sweep may trip the live guard before the next paired
            # encoder update. Brake immediately, then plan from stopped data.
            if reason.endswith("有障碍物") and self.path_blocked(
                self.floor.live_hits(self.pose, self.lidar.ranges, self.lidar.mast_bins)
            ):
                self.brake_for_detour(now)
            else:
                self.stop(reason)
            return
        if self.direction and self.direction != direction:
            d.release(self.owner)
            self.direction = None
            return
        metric = abs(error) * 5 if turning else distance
        action = "turn" if turning else "forward"
        if self.previous_direction != action or metric < self.best_error - 0.12:
            self.previous_direction, self.progress_at, self.best_error = action, now, metric
        if now - self.progress_at > 4:
            self.stop("小车未能继续接近目标，已停车")
        elif self.direction:
            d.keep(self.owner, direction)
        elif d.settled:
            if d.press(self.owner, direction, SETTINGS) != "requested":
                self.stop("底盘拒绝导航指令")
            else:
                self.direction = direction
                if turning:
                    # Limit pivot travel before the next 4 Hz pose arrives. Wait for a
                    # fresh stopped pose before sending another pulse or moving forward.
                    self.turn_duration = min(0.65, max(0.15, (abs(error) - 0.045) / 1.55))
                    # A serial control window can open after the requested
                    # pulse would already have ended. Time from the drive ACK.
                    self.turn_until = math.inf if d.session else now + self.turn_duration
        if steering and self.direction == "forward" and d.hold == (self.owner, "forward"):
            # Differential-drive curvature to a point on the path. Bound both
            # wheels by the speed used for the live clearance check.
            speed = min(SPEED, d.speed_limit, max(50, distance * CELL_MM * 0.7))
            offset = min(0.85, max(-0.85, d.track_mm * math.sin(error) / max(distance * CELL_MM, 120)))
            factor = speed / (1 + abs(offset))
            d.command = dict(
                op="drive",
                left_mm_s=round(factor * (1 - offset)),
                right_mm_s=round(factor * (1 + offset)),
                acceleration="smooth",
            )
