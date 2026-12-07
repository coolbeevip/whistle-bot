# SPDX-License-Identifier: Apache-2.0
import math
import unittest

import numpy as np

from mapping import CELL_MM, Grid
from room_course import HOUSE, room_scan
from scan_matching import BEAMS, Keyframe, ScanMatcher, rotate


def return_to_start():
    grid = Grid((0, 0, 0))
    route = [(0, 0), (800, 0), (800, 600), (-200, 600), (-200, 0), (0, 0)]
    travel = 0
    for start, end in zip(route, route[1:]):
        length = math.dist(start, end)
        for distance in np.linspace(0, length, math.ceil(length/60) + 1):
            t = distance/length
            x, y = ((1-t)*a+t*b for a,b in zip(start, end))
            drift = (travel+distance)/1000
            raw = (x+38*drift, y-22*drift, .014*drift)
            grid.scan(raw, room_scan(x, y, 0, HOUSE))
        travel += length
    x, y, yaw = grid.pose
    return raw, (x*CELL_MM, y*CELL_MM, yaw)


def wall_error(pose):
    # Distances from the final scan endpoints to the closest true wall segment.
    points = BEAMS * np.array(room_scan(0, 0, 0, HOUSE))[:, None]
    points = rotate(points, pose[2]) + pose[:2]
    distances = []
    for axis, edge, low, high in HOUSE:
        other = points[:, 1-axis]
        distances.append(np.hypot(points[:, axis]-edge, other-np.clip(other, low, high)))
    return np.percentile(np.min(distances, axis=0), 90)


class ScanMatchingTests(unittest.TestCase):
    def test_relocalization_confirms_adjacent_returns_across_the_sweep(self):
        pose = (540, -820, .83)
        ranges = np.array(room_scan(0, 0, 0))
        reference = BEAMS * ranges[:, None]
        frame = Keyframe(pose, reference, ranges > 0)
        # At a depth edge a live return can belong to the adjacent reference
        # beam. Spread the edges over the sweep to exercise the overlap check.
        live = reference.copy()
        for i in range(0, 180, 3):
            frame.points[i] = 2 * reference[i]
            frame.ranges[i] *= 2
            live[i] = BEAMS[i] * ranges[(i+1) % 180]
        self.assertTrue(frame.confirms_pose(live, pose))
        self.assertFalse(frame.confirms_pose(live[:40], pose))
        self.assertFalse(frame.confirms_pose(live + (700, 400), pose))

    def test_revisit_aligns_walls_with_known_odometry_drift(self):
        raw, mapped = return_to_start()
        self.assertGreater(wall_error(raw), 100)
        self.assertLess(wall_error(mapped), 15)
        self.assertLess(math.hypot(*mapped[:2]), 10)
        self.assertLess(abs(mapped[2]), math.radians(.5))

    def test_pivot_slip_and_reacquisition_after_odometry_stops(self):
        grid = Grid((0, 0, 0))
        grid.scan((0, 0, 0), room_scan(0, 0, 0, HOUSE))
        true_yaw, wheel_yaw = map(math.radians, (-53, -68))
        wheels = (15, -20, wheel_yaw)
        before = grid.snapshot()
        grid.scan(wheels, [0]*179 + [400])
        self.assertEqual(grid.snapshot(), before)
        self.assertFalse(grid.matcher.aligned)
        grid.scan(wheels, room_scan(0, 0, true_yaw, HOUSE))
        self.assertTrue(grid.matcher.aligned)
        self.assertLess(abs(grid.pose[2]-true_yaw), math.radians(1))
        self.assertLess(math.hypot(*grid.pose[:2]) * CELL_MM, 10)

    def test_single_wall_and_blind_beams_do_not_constrain_odometry(self):
        matcher = ScanMatcher((0, 0, 0))
        wall = [(0, 1000, -3000, 3000)]
        matcher.update((0, 0, 0), room_scan(0, 0, 0, wall), ())
        raw = (105, 20, .03)
        self.assertEqual(matcher.update(raw, room_scan(100, 0, 0, wall), ()), raw)
        blocked = ScanMatcher((0, 0, 0))
        blocked.update((0, 0, 0), room_scan(0, 0, 0, HOUSE), range(170))
        self.assertFalse(blocked.frames)
