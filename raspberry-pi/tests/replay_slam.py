# SPDX-License-Identifier: Apache-2.0
"""Offline comparison. Put BreezySLAM's built Python binding on PYTHONPATH."""
import argparse
import json
import math
import time

import numpy as np
from breezyslam.algorithms import RMHC_SLAM
from breezyslam.sensors import Laser

from lidar import CAMERA_MAST_BINS
from mapping import CELL_MM, Grid
from room_course import CORRIDOR, room_scan


def corridor():
    x = y = yaw = ox = oy = heading = 0.
    for i in range(650):
        distance = 10 if 0 < i <= 310 or 360 < i else 0
        turn = math.pi/100 if 310 < i <= 360 else 0
        x += distance*math.cos(yaw)
        y += distance*math.sin(yaw)
        yaw += turn
        ox += 1.02*distance*math.cos(heading)
        oy += 1.02*distance*math.sin(heading)
        heading += 1.03*turn
        ranges = room_scan(x, y, yaw, CORRIDOR)
        for beam in CAMERA_MAST_BINS:
            ranges[beam] = 0
        yield dict(t=i/10, ranges=ranges, odom=(ox, oy, heading), truth=(x, y, yaw))


def replay(samples):
    grid = None
    slam = RMHC_SLAM(Laser(181, 10., 360., 8000), 400, 20, hole_width_mm=200, random_seed=7)
    stats = {name: {"ms": [], "error_mm": []} for name in ("current", "breezy")}
    for sample in samples:
        stamp, odom, ranges = sample["t"], sample["odom"], sample["ranges"]
        if grid is None:
            previous = odom
            first_yaw = odom[2]
            last_stamp = stamp
            grid = Grid(odom)
        delta = math.remainder(odom[2]-previous[2], math.tau)
        mid = previous[2]+delta/2
        distance = (odom[0]-previous[0])*math.cos(mid) + (odom[1]-previous[1])*math.sin(mid)
        t = time.perf_counter()
        grid.scan(odom, ranges, CAMERA_MAST_BINS)
        stats["current"]["ms"].append((time.perf_counter()-t)*1000)
        # CoreSLAM models -180..180 inclusive, clockwise in image coordinates.
        # Negative returns are ignored. Zero would carve an 8 m free ray.
        t = time.perf_counter()
        scan = [ranges[(i-90) % 180] or -1 for i in range(181)]
        slam.update(scan, (distance, -math.degrees(delta), stamp-last_stamp))
        stats["breezy"]["ms"].append((time.perf_counter()-t)*1000)
        if "truth" in sample:
            bx, by, _ = slam.getpos()
            truth = sample["truth"][:2]
            stats["breezy"]["error_mm"].append(math.dist((bx-10000, 10000-by), truth))
            stats["current"]["error_mm"].append(math.dist(tuple(v*CELL_MM for v in grid.pose[:2]), truth))
        previous, last_stamp = odom, stamp
    if grid is None:
        raise ValueError("empty recording")
    buf = bytearray(400*400)
    slam.getmap(buf)
    x, y, yaw = grid.pose
    bx, by, degrees = slam.getpos()
    c, s = math.cos(first_yaw), math.sin(first_yaw)
    current_end = (CELL_MM*(c*x+s*y), CELL_MM*(c*y-s*x))
    print("end pose disagreement (mm, deg)", round(math.dist(current_end, (bx-10000,10000-by)), 1),
          round(abs(math.remainder(math.degrees(yaw-first_yaw)+degrees, 360)), 1))
    if stats["current"]["error_mm"]:
        occupied = [(cx*CELL_MM, cy*CELL_MM) for (cx, cy), value in grid.cells.items() if value > 0]
        rows, cols = np.where(np.frombuffer(buf, np.uint8).reshape(400, 400) < 100)
        for name, points in (("current", occupied), ("breezy", zip((cols-200)*50, (200-rows)*50))):
            stats[name]["wall_error_mm"] = [min(
                math.hypot((x,y)[axis]-edge, max(low-(x,y)[1-axis], (x,y)[1-axis]-high, 0))
                for axis, edge, low, high in CORRIDOR) for x, y in points]
    for name, measures in stats.items():
        print(name, "frames", len(measures["ms"]), "median/p95", {
            k: np.percentile(v, [50, 95]).round(1).tolist() for k, v in measures.items() if v})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recording", help="JSONL with t (seconds), odom (mm, mm, rad) and 180 ranges (mm)")
    args = parser.parse_args()
    if args.recording:
        with open(args.recording) as source:
            replay(json.loads(line) for line in source)
    else:
        replay(corridor())
