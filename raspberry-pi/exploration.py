# SPDX-License-Identifier: Apache-2.0
from collections import deque
from itertools import islice
import math
import time

import numpy as np


MAP_SPEED_LIMITS = (100, 120, 150)  # mm/s
DEFAULT_MAP_SPEED = MAP_SPEED_LIMITS[0]

NEIGHBORS = ((1, 0), (0, 1), (-1, 0), (0, -1))


class Explorer:
    def __init__(self, clearance_mm, cell_mm):
        self.cell_mm = cell_mm
        self.clearance = clearance_mm
        radius = math.ceil(clearance_mm / cell_mm)
        self.footprint = [(x, y) for x in range(-radius, radius+1)
                          for y in range(-radius, radius+1) if x*x + y*y <= radius*radius]
        # Leave two extra cells for scan quantization and braking while travelling.
        self.wall_margin = [(x, y) for x in range(-radius-2, radius+3)
                            for y in range(-radius-2, radius+3)
                            if radius*radius < x*x+y*y <= (radius+2)**2]
        self.sight_lines = []
        for angle in range(0, 360, 15):
            dx, dy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
            self.sight_lines.append([(round(dx*n), round(dy*n)) for n in range(1, radius+9)])
        self.visited = set()
        self.view_radius = max(1, radius // 2)
        self.search = None
        self.path = deque()
        self.last_pose = None
        self.last_progress = 0
        self.empty_scans = 0
        self.last_empty_revision = None
        self.missing_front_since = None
        self.front_scans = deque()
        self.scan_heading = None
        self.scan_origin = None
        self.scan_started = 0
        self.scan_attempts = 0
        self.detour_headings = []
        self.detour_target = None
        self.wheel_bias = 0.0
        self.aligning = False
        self.forward_mm_s = DEFAULT_MAP_SPEED
        self.recent_speeds = deque()

    def travel_speed(self, ranges, distance_mm, error, cap):
        # Keep the fastest setting for a long, observed, nearly straight leg.
        front = ranges[-6:] + ranges[:7]
        sides = (ranges[7:53], ranges[-52:-6])
        nearest = min((mm for mm in front if mm), default=0)
        if nearest < self.clearance + 300 or distance_mm < 150:
            return min(cap, 70)
        for side in sides:
            observed = [mm for mm in side if mm]
            if len(observed) < .75*len(side) or min(observed) < self.clearance + 150:
                return min(cap, 80)
        if (not all(front) or nearest < self.clearance + 800 or distance_mm < 350
                or abs(error) > .10 or self.detour_target is not None and self.path[0] == self.detour_target):
            return min(cap, DEFAULT_MAP_SPEED)
        return cap

    def forward_clearance(self, speed, now):
        # Use the peak recent request even just after the operator reduces the
        # cap. Model 0.5 s reaction and 150 mm/s² deceleration; keep the
        # existing one-cell margin as a floor.
        while self.recent_speeds and now - self.recent_speeds[0][0] > 1.5:
            self.recent_speeds.popleft()
        peak = max(speed, max((v for _, v in self.recent_speeds), default=0))
        return self.clearance + max(self.cell_mm, .5*peak + peak**2/300)

    def front_clear(self, grid, ranges, now, scan_at, limit=None):
        front = ranges[-6:] + ranges[:7]
        if limit is None:
            limit = self.clearance + self.cell_mm
        if any(0 < mm <= limit for mm in front):
            raise ValueError("前方障碍物过近")
        x, y, yaw = grid.pose
        while self.front_scans and now - self.front_scans[0][0] > .3:
            self.front_scans.popleft()
        if not self.front_scans or self.front_scans[-1][1] != grid.revision:
            self.front_scans.append((scan_at, grid.revision, x, y, yaw, front))
        missing = {i for i, mm in enumerate(front) if not mm}
        for _, _, px, py, heading, previous in self.front_scans:
            if not missing:
                break
            if (math.hypot(x-px, y-py)*self.cell_mm <= 10 and
                    abs(math.remainder(yaw-heading, math.tau)) <= math.radians(.5)):
                # Only fill a dropout with a recent observation of the same beam
                # from essentially the same pose, with additional distance margin.
                missing.difference_update(i for i, mm in enumerate(previous) if mm > limit + 25)
        return not missing

    def mark_viewpoint(self, point):
        x, y = point
        for dx in range(-self.view_radius, self.view_radius + 1):
            for dy in range(-self.view_radius, self.view_radius + 1):
                self.visited.add((x+dx, y+dy))

    def clear(self, cells, x, y):
        return all(cells.get((x+dx, y+dy), 1) <= 0 for dx, dy in self.footprint)

    def wall_distance_sq(self, cells, x, y):
        return min((dx*dx+dy*dy for dx, dy in self.wall_margin if cells.get((x+dx, y+dy), 0) > 0),
                   default=math.inf)

    def clear_leg(self, cells, start, end, margin):
        return all(self.clear(cells, x, y) and self.wall_distance_sq(cells, x, y) >= margin
                   for y in range(min(start[1], end[1]), max(start[1], end[1]) + 1)
                   for x in range(min(start[0], end[0]), max(start[0], end[0]) + 1))

    def clear_arc(self, grid, error, curvature, margin):
        x, y, yaw = grid.pose
        arc_length = 2*error/curvature
        steps = math.ceil(arc_length * 2)  # Sample at most half a map cell apart.
        for step in range(1, steps+1):
            angle = yaw + 2*error*step/steps
            cx = round(x + (math.sin(angle)-math.sin(yaw))/curvature)
            cy = round(y + (math.cos(yaw)-math.cos(angle))/curvature)
            if not self.clear(grid.cells, cx, cy) or self.wall_distance_sq(grid.cells, cx, cy) < margin:
                return False
        return True

    def steering(self, grid, ranges, target, error, track_mm, margin, stop_limit=None):
        # Pure pursuit: a circle tangent to the current heading through the
        # waypoint. Its curvature times half the track is the wheel-speed bias.
        x, y, _ = grid.pose
        distance = math.hypot(target[0]-x, target[1]-y)
        if distance < .7:
            return "wait"
        limit = .60 if track_mm else .30
        if target == self.detour_target:
            limit = .09
        if self.aligning:
            limit = min(limit, .15)
        if abs(error) < limit:
            if not track_mm or abs(error) < .025:
                self.aligning = False
                return "forward"
            curvature = 2*math.sin(error)/distance  # inverse map cells
            bias = curvature * track_mm / (2*self.cell_mm)
            # Check the curved corridor as well as the straight shortcut.
            # Both wheels must keep rolling forward. If space is tight, pivot.
            end_bin = -round(math.degrees(error)/2)
            inside = range(min(-6, end_bin-6), max(6, end_bin+6)+1)
            if stop_limit is None:
                stop_limit = self.clearance + self.cell_mm
            side_clear = all(ranges[i % 180] > stop_limit
                             for i in inside if abs(i) > 6)
            if abs(bias) <= .65 and side_clear and self.clear_arc(grid, error, curvature, margin):
                self.wheel_bias = bias
                self.aligning = False
                return "forward"
        self.aligning = True
        return "left" if error > 0 else "right"

    def alternate_waypoint(self, grid, ranges, target):
        x, y, yaw = grid.pose
        here = round(x), round(y)
        margin = self.wall_distance_sq(grid.cells, *here)
        if not any(ranges[-45:] + ranges[:46]):
            return None
        wanted = math.atan2(target[1]-y, target[0]-x)
        for offset in (25, -25, 45, -45, 70, -70, 95, -95, 125, -125, 155, -155, 180):
            angle = wanted + math.radians(offset)
            end = round(x + 5*math.cos(angle)), round(y + 5*math.sin(angle))
            heading = math.atan2(end[1]-y, end[0]-x)
            if any(abs(math.remainder(heading-tried, math.tau)) < .32 for tried in self.detour_headings):
                continue
            center = round(math.degrees(yaw-heading)/2)
            limit = self.clearance + (1 + math.hypot(end[0]-x, end[1]-y))*self.cell_mm
            if (all(ranges[(center+i) % 180] > limit for i in range(-6, 7)) and
                    self.clear_leg(grid.cells, here, end, margin)):
                return end
        return None

    def find_path(self, cells, start, yaw=0):
        # Take one consistent planning snapshot. Validate the next leg against live cells
        # before each command. Padding covers the full sight line beyond the map edge.
        margin = max(len(line) for line in self.sight_lines) + 2
        xs, ys = zip(*cells)
        left, bottom = min(xs) - margin, min(ys) - margin
        width, height = max(xs) - left + margin + 1, max(ys) - bottom + margin + 1
        unknown = np.ones((height, width), dtype=bool)
        occupied = np.zeros_like(unknown)
        indices = np.asarray(ys) - bottom, np.asarray(xs) - left
        unknown[indices] = False
        occupied[indices] = np.fromiter(cells.values(), dtype=np.int8) > 0

        # A viewpoint can see a frontier only if no wall or intervening unknown cell
        # cuts its sight line. Evaluate each ray across the raster in one pass.
        def shift(mask, dx, dy):
            return np.roll(mask, (-dy, -dx), axis=(0, 1))
        near_wall = np.zeros_like(unknown)
        unknown_neighbors = np.zeros_like(unknown, dtype=np.uint8)
        for dx, dy in NEIGHBORS:
            near_wall |= shift(occupied, dx, dy)
            unknown_neighbors += shift(unknown, dx, dy)
        open_cell = ~(occupied | unknown)
        traversable = open_cell.copy()
        frontier = unknown & (unknown_neighbors >= 3)
        for dx, dy in self.footprint:
            traversable &= shift(open_cell, dx, dy)
            frontier &= ~shift(occupied, dx, dy)
        wall_distance = np.full(unknown.shape, max(dx*dx+dy*dy for dx, dy in self.wall_margin)+1,
                               dtype=np.int32)
        for dx, dy in self.wall_margin:
            np.minimum(wall_distance, dx*dx+dy*dy, out=wall_distance, where=shift(occupied, dx, dy))
        start_margin = wall_distance[start[1]-bottom, start[0]-left]
        # Label adjoining unknown edge cells. A doorway spanning several cells
        # is one frontier; isolated gaps along a wall should not dominate a room.
        adjacent_free = np.zeros_like(unknown)
        neighbors8 = [(dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
        for dx, dy in neighbors8:
            adjacent_free |= shift(open_cell, dx, dy)
        frontier &= adjacent_free & ~near_wall
        labels = np.zeros(unknown.shape, dtype=np.int32)
        rows, cols = frontier.nonzero()
        edges = set(zip(cols.tolist(), rows.tolist()))
        if not edges and start_margin == wall_distance.max():
            return deque()
        group = 0
        while edges:
            group += 1
            stack = [edges.pop()]
            while stack:
                x, y = stack.pop()
                labels[y, x] = group
                for dx, dy in neighbors8:
                    point = x+dx, y+dy
                    if point in edges:
                        edges.remove(point)
                        stack.append(point)

        open_ray = open_cell & ~near_wall
        region = np.zeros_like(labels)
        gain = np.zeros(unknown.shape, dtype=np.float32)
        slice_start = time.monotonic()
        for line in self.sight_lines:
            sight = traversable.copy()
            unseen = np.zeros_like(unknown)
            for radius, (dx, dy) in enumerate(line, 1):
                ahead = shift(labels, dx, dy)
                enters = sight & (ahead != 0)
                np.copyto(region, ahead, where=enters)
                unseen = (unseen & shift(unknown, dx, dy)) | enters
                # Area of the angular wedge in this radial interval, up to a
                # shared constant. Count only unknown cells beyond a visible edge.
                gain += (2*radius-1) * unseen
                sight &= shift(open_ray, dx, dy)
            if time.monotonic() - slice_start >= .012:
                yield
                slice_start = time.monotonic()

        # Four-connected BFS gives obstacle-aware distances. Include the time
        # spent turning and settling along that route in the candidate ranking.
        queue = deque([(start, 0., yaw)])
        parent = {start: None}
        best = {}
        target = None
        while queue:
            point, seconds, heading = queue.popleft()
            x, y = point
            row, col = y-bottom, x-left
            if point != start and wall_distance[row, col] > start_margin:
                target = point
                break
            label = region[row, col]
            if label and point not in self.visited and point != start:
                score = float(gain[row, col]) / (1 + seconds)
                if label not in best or score > best[label][0]:
                    best[label] = score, point
            for dx, dy in NEIGHBORS:
                nxt = x+dx, y+dy
                if (nxt not in parent and traversable[row+dy, col+dx] and
                        wall_distance[row+dy, col+dx] >= start_margin):
                    turn = math.atan2(dy, dx)
                    angle = abs(math.remainder(turn-heading, math.tau))
                    travel = self.cell_mm/100 + angle/.6 + (.15 if angle > .30 else 0)
                    parent[nxt] = point
                    queue.append((nxt, seconds + travel, turn))
            if time.monotonic() - slice_start >= .012:
                yield
                slice_start = time.monotonic()
        if target is None and best:
            target = max(best.values())[1]
        path = deque()
        while target is not None and target != start:
            path.appendleft(target)
            target = parent[target]
        return path

    def direction(self, grid, ranges, now, scan_at=None, track_mm=0, speed_cap=DEFAULT_MAP_SPEED):
        self.wheel_bias = 0.0
        scan_at = now if scan_at is None else scan_at
        if now - scan_at > .3:
            return "wait"
        x, y, yaw = grid.pose
        here = round(x), round(y)
        self.mark_viewpoint(here)
        if not self.clear(grid.cells, *here):
            raise ValueError("车身周围净空不足")
        if any(0 < mm < self.clearance for mm in ranges):
            raise ValueError("车身附近有障碍物")
        if self.scan_heading is not None:
            error = math.remainder(self.scan_heading - yaw, math.tau)
            if abs(error) > .12:
                if now - self.scan_started > 3:
                    raise ValueError("前方持续缺少雷达测距，补扫转向超时")
                return "left" if error > 0 else "right"
            self.scan_heading = None
            self.path.clear()
            return "wait"
        while self.path and math.hypot(self.path[0][0]-x, self.path[0][1]-y) < .7:
            self.visited.add(self.path.popleft())
        if self.path and not self.clear(grid.cells, *self.path[0]):
            self.path.clear()
        if not self.path:
            self.last_pose = None
            if not self.search:
                self.search = self.find_path(grid.cells, here, yaw)
            try:
                next(self.search)
                return "wait"
            except StopIteration as result:
                self.search = None
                self.path = result.value
                if self.path:
                    self.mark_viewpoint(self.path[-1])
            if not self.path:
                if self.last_empty_revision != grid.revision:
                    self.empty_scans += 1
                    self.last_empty_revision = grid.revision
                return "done" if self.empty_scans >= 3 else "wait"
        self.empty_scans = 0
        if self.last_pose is None or (math.hypot(x-self.last_pose[0], y-self.last_pose[1]) > .25
                                      or abs(math.remainder(yaw-self.last_pose[2], math.tau)) > .1):
            self.last_pose = grid.pose
            self.last_progress = now
        elif now - self.last_progress > 3:
            raise ValueError("小车未能按计划移动")
        # Take the farthest short cut whose whole bounding box has verified
        # footprint and braking clearance. Recheck the segment on every scan.
        margin = self.wall_distance_sq(grid.cells, *here)
        candidates = list(islice(self.path, 10))
        for index in range(len(candidates) - 1, -1, -1):
            tx, ty = candidates[index]
            if index and math.hypot(tx-x, ty-y) > 10:
                continue
            if self.clear_leg(grid.cells, here, (tx, ty), margin):
                for _ in range(index):
                    self.path.popleft()
                break
        else:
            self.path.clear()
            return "wait"
        error = math.remainder(math.atan2(ty-y, tx-x) - yaw, math.tau)
        distance = math.hypot(tx-x, ty-y)*self.cell_mm
        desired = self.travel_speed(ranges, distance, error, speed_cap)
        stop_limit = self.forward_clearance(desired, now)
        direction = self.steering(grid, ranges, (tx, ty), error, track_mm, margin, stop_limit)
        if direction == "forward":
            if not self.front_clear(grid, ranges, now, scan_at, stop_limit):
                if self.missing_front_since is None:
                    self.missing_front_since = now
                if now - self.missing_front_since >= .6:
                    # Stop translation and look from another bearing before replanning.
                    # Limit rescans at one location if the blind direction persists.
                    if self.scan_origin is None or math.hypot(x-self.scan_origin[0], y-self.scan_origin[1]) > 2:
                        self.scan_origin = x, y
                        self.scan_attempts = 0
                        self.detour_headings.clear()
                    alternate = self.alternate_waypoint(grid, ranges, (tx, ty))
                    if alternate is not None and self.scan_attempts < 5:
                        self.detour_target = alternate
                        self.detour_headings.append(math.atan2(alternate[1]-y, alternate[0]-x))
                        self.path = deque([alternate])
                    elif self.scan_attempts >= 2:
                        raise ValueError("前方持续缺少雷达测距，未找到可确认的绕行路线")
                    else:
                        self.scan_heading = yaw + (.45 if self.scan_attempts == 0 else -.8)
                    self.scan_attempts += 1
                    self.scan_started = now
                    self.missing_front_since = None
                self.last_progress = now
                return "wait"
            # Increase the wheel-speed ceiling gradually; reductions take effect
            # immediately. Restart conservatively after a gap in forward travel.
            previous = self.recent_speeds[-1] if self.recent_speeds else None
            if previous and now - previous[0] <= .3:
                self.forward_mm_s = min(desired, previous[1] + 60*max(0, now-previous[0]))
            else:
                self.forward_mm_s = min(desired, 80)
            self.recent_speeds.append((now, self.forward_mm_s))
        self.missing_front_since = None
        return direction
