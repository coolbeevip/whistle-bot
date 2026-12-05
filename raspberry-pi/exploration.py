# SPDX-License-Identifier: Apache-2.0
from collections import deque
import math


NEIGHBORS = ((1, 0), (0, 1), (-1, 0), (0, -1))


class Explorer:
    def __init__(self, clearance_mm, cell_mm):
        self.cell_mm = cell_mm
        self.clearance = clearance_mm
        radius = math.ceil(clearance_mm / cell_mm)
        self.footprint = [(x, y) for x in range(-radius, radius+1)
                          for y in range(-radius, radius+1) if x*x + y*y <= radius*radius]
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

    def mark_viewpoint(self, point):
        x, y = point
        for dx in range(-self.view_radius, self.view_radius + 1):
            for dy in range(-self.view_radius, self.view_radius + 1):
                self.visited.add((x+dx, y+dy))

    def clear(self, cells, x, y):
        return all(cells.get((x+dx, y+dy), 1) <= 0 for dx, dy in self.footprint)

    def near_unknown(self, cells, x, y):
        for line in self.sight_lines:
            for dx, dy in line:
                cx, cy = x+dx, y+dy
                if any(cells.get((cx+nx, cy+ny), 0) > 0 for nx, ny in NEIGHBORS):
                    break
                value = cells.get((cx, cy))
                if value is None:
                    if (sum((cx+nx, cy+ny) not in cells for nx, ny in NEIGHBORS) >= 3
                            and all(cells.get((cx+fx, cy+fy), 0) <= 0 for fx, fy in self.footprint)):
                        return True
                    break
                if value > 0:
                    break
        return False

    def find_path(self, cells, start):
        queue = deque([start])
        parent = {start: None}
        checked = 0
        while queue:
            x, y = point = queue.popleft()
            if point != start and point not in self.visited and self.near_unknown(cells, x, y):
                path = deque()
                while parent[point] is not None:
                    path.appendleft(point)
                    point = parent[point]
                return path
            for dx, dy in NEIGHBORS:
                nxt = x+dx, y+dy
                if nxt not in parent and self.clear(cells, *nxt):
                    parent[nxt] = point
                    queue.append(nxt)
            checked += 1
            if checked % 120 == 0:
                yield
        return deque()

    def direction(self, grid, ranges, now):
        x, y, yaw = grid.pose
        here = round(x), round(y)
        self.mark_viewpoint(here)
        if not self.clear(grid.cells, *here):
            raise ValueError("车身周围净空不足")
        while self.path and math.hypot(self.path[0][0]-x, self.path[0][1]-y) < .7:
            self.visited.add(self.path.popleft())
        if self.path and not self.clear(grid.cells, *self.path[0]):
            self.path.clear()
        if not self.path:
            self.last_pose = None
            if not self.search:
                self.search = self.find_path(grid.cells, here)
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
        tx, ty = self.path[0]
        if not self.clear(grid.cells, tx, ty):
            self.path.clear()
            return "wait"
        error = math.remainder(math.atan2(ty-y, tx-x) - yaw, math.tau)
        direction = "forward" if abs(error) < .30 else "left" if error > 0 else "right"
        if any(0 < mm < self.clearance for mm in ranges):
            raise ValueError("车身附近有障碍物")
        if direction == "forward":
            forward = ranges[-6:] + ranges[:7]
            if any(mm <= self.clearance + self.cell_mm for mm in forward):
                raise ValueError("前方净空不足或雷达缺测")
        return direction
