# SPDX-License-Identifier: Apache-2.0
import math
import tempfile
import time
import unittest

from chassis import Chassis, DEFAULTS
from lidar import Lidar
from mapping import Mapping, MapStore


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.drive = Chassis(lambda target, result: None)
        self.drive.online = self.drive.settled = True
        self.drive.odom_frame = (1, 17, 4)
        self.lidar = Lidar()
        self.mapping = Mapping(self.drive, self.lidar)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mapping.store = MapStore(folder.name)
        self.observe((0, 0, 0))
        self.mapping.start("phone", self.now)
        self.drive.operator_ready = True

    def observe(self, pose):
        self.lidar.publish(front=1000, right=500, rear=None, left=None,
                           ranges_mm=[1000] + [0]*44 + [500] + [0]*134)
        self.now = time.monotonic()
        self.drive.odom = pose
        self.drive.odom_at = self.now

    def test_fixed_walls_and_vehicle_pose_share_a_metric_frame(self):
        grid = self.mapping.grid
        self.assertGreater(grid.cells[20, 0], 0)
        self.assertLess(grid.cells[8, 0], 0)
        self.assertGreater(grid.cells[0, -10], 0)
        self.assertNotIn((-4, 0), grid.cells)
        self.observe((0, 0, math.pi/2))
        self.mapping.tick(self.now)
        self.assertEqual(grid.snapshot()["pose"], (0, 0, math.pi/2))
        self.assertGreater(grid.cells[0, 20], 0)
        self.observe((0, 250, math.pi/2))
        self.mapping.tick(self.now)
        self.assertEqual(grid.snapshot()["pose"], (0, 5, math.pi/2))

    def test_lost_odometry_stops_motion_and_recovery_requires_a_new_press(self):
        self.assertEqual(self.drive.press("phone", "forward", DEFAULTS), "requested")
        before = self.mapping.grid.snapshot()
        self.drive.odom = None
        self.mapping.tick(self.now)
        self.assertIsNone(self.drive.hold)
        self.assertEqual(self.mapping.reason, "定位丢失")
        self.observe((0, 0, 0))
        self.mapping.tick(self.now)
        self.assertEqual(self.mapping.phase, "paused")
        self.assertEqual(self.mapping.grid.snapshot(), before)
        self.mapping.start("phone", self.now, resume=True)
        self.assertEqual(self.mapping.phase, "running")
        self.assertIsNone(self.drive.hold)

    def test_scan_expiry_and_phone_timeout_each_pause_the_current_draft(self):
        key = self.mapping.key
        self.lidar.sample_at -= 2
        self.mapping.tick(self.now)
        self.assertEqual(self.mapping.reason, "雷达数据中断")
        self.observe((0, 0, 0))
        self.mapping.start("phone", self.now, resume=True)
        self.mapping.tick(self.now + 1)
        self.assertEqual(self.mapping.reason, "控制连接中断")
        self.assertEqual(self.mapping.key, key)
        self.assertIsNone(self.drive.operator)
