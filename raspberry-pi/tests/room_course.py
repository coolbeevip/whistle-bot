# SPDX-License-Identifier: Apache-2.0
import math


def room_scan(x, y, yaw):
    walls = [
        (0, -1200, -900, 900), (1, -900, -1200, 1400),
        (0, 1400, -900, 2500), (1, 2500, 650, 1400),
        (0, 650, 900, 2500), (1, 900, -1200, 650),
    ]
    ranges = []
    for index in range(180):
        angle = yaw - math.radians(index*2)
        dx, dy = math.cos(angle), math.sin(angle)
        hits = []
        for axis, edge, low, high in walls:
            origin, step, other, cross = (x, dx, y, dy) if axis == 0 else (y, dy, x, dx)
            if abs(step) > 1e-8:
                distance = (edge - origin) / step
                if distance > 0 and low <= other + distance * cross <= high:
                    hits.append(distance)
        mm = round(min(hits)) if hits else 0
        ranges.append(mm if 100 <= mm <= 8000 else 0)
    return ranges
