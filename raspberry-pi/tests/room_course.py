# SPDX-License-Identifier: Apache-2.0
import math


ROOM = [
    (0, -1200, -900, 900), (1, -900, -1200, 1400),
    (0, 1400, -900, 2500), (1, 2500, 650, 1400),
    (0, 650, 900, 2500), (1, 900, -1200, 650),
]

# Two right-angle bends hide the far room until the rover reaches the second bend.
CORRIDOR = [
    (1, -800, -1200, 3900), (0, 3900, -800, 4200),
    (1, 4200, -1000, 3900), (0, -1000, 2800, 4200),
    (1, 2800, -1000, 2500), (0, 2500, 800, 2800),
    (1, 800, -1200, 2500), (0, -1200, -800, 800),
]


# South living room and two north bedrooms share a partition with two open
# doorways. Each list contains the wall segments bounding that room.
HOUSE_ROOMS = {
    "living": [(1, -1000, -1300, 4300), (0, -1300, -1000, 1000), (0, 4300, -1000, 1000),
               (1, 1000, -1300, -700), (1, 1000, 300, 2600), (1, 1000, 3600, 4300)],
    "west": [(0, -1300, 1000, 3500), (1, 3500, -1300, 1500), (0, 1500, 1000, 3500),
             (1, 1000, -1300, -700), (1, 1000, 300, 1500)],
    "east": [(0, 4300, 1000, 3500), (1, 3500, 1500, 4300), (0, 1500, 1000, 3500),
             (1, 1000, 1500, 2600), (1, 1000, 3600, 4300)],
}
HOUSE = list(dict.fromkeys(wall for walls in HOUSE_ROOMS.values() for wall in walls))
# Cabinet against the south wall.
HOUSE += [(0, 1200, -1000, -550), (1, -550, 1200, 2000), (0, 2000, -1000, -550)]


def room_scan(x, y, yaw, walls=ROOM):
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
