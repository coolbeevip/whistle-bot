# SPDX-License-Identifier: Apache-2.0
import math
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest

from chassis import Chassis, DEFAULTS
from lidar import Lidar
from mapping import Mapping, MapStore
from room_course import room_scan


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

    def test_closed_room_finishes_then_open_door_adds_floor_to_same_draft(self):
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        def scan(door_open):
            ranges = []
            for i in range(180):
                angle = math.radians(i*2)
                dx, dy = math.cos(angle), math.sin(angle)
                walls = [1000 / max(abs(dx), 1e-8), 1000 / max(abs(dy), 1e-8)]
                if door_open and dx > 0 and abs(1000*dy/dx) < 420:
                    walls[0] = 1800/dx
                ranges.append(round(min(walls)))
            self.lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90],
                               left=ranges[135], ranges_mm=ranges)
        scan(False)
        self.mapping.start("phone", self.now, mode="auto")
        key = self.mapping.key
        self.drive.operator_ready = True
        for _ in range(120):
            scan(False)
            self.mapping.tick(self.now)
            if self.mapping.phase == "preview":
                break
        self.assertEqual(self.mapping.phase, "preview")
        self.assertNotIn((30, 0), self.mapping.grid.cells)
        scan(True)
        self.mapping.start("phone", self.now, resume=True)
        self.assertEqual(self.mapping.key, key)
        self.assertLess(self.mapping.grid.cells[30, 0], 0)

    def test_auto_motion_requires_live_front_clearance_and_a_connected_operator(self):
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        ranges = [1000]*180
        ranges[15:40] = [3500]*25
        self.lidar.publish(front=1000, right=1000, rear=1000, left=1000, ranges_mm=ranges)
        self.mapping.start("phone", self.now, mode="auto")
        self.drive.operator_ready = True
        for _ in range(200):
            self.mapping.tick(self.now)
            if self.drive.hold:
                break
        self.assertEqual(self.drive.hold, ("phone", "forward"))
        self.drive.odom = None
        self.mapping.tick(self.now)
        self.assertEqual(self.mapping.reason, "定位丢失")
        self.assertIsNone(self.drive.hold)
        self.drive.odom = (0, 0, 0)
        self.mapping.start("phone", self.now, resume=True)
        self.assertEqual(self.mapping.mode, "auto")
        self.mapping.tick(self.now + .7)
        self.assertEqual(self.mapping.reason, "控制连接中断")
        self.assertIsNone(self.drive.operator)
        ranges[0] = 0
        self.lidar.publish(front=1000, right=1000, rear=1000, left=1000, ranges_mm=ranges)
        self.mapping.start("phone", self.now, resume=True)
        self.drive.operator_ready = True
        for _ in range(200):
            self.mapping.tick(self.now)
            if self.mapping.phase == "paused" or self.drive.hold:
                break
        self.assertEqual(self.mapping.reason, "前方净空不足或雷达缺测")
        self.assertIsNone(self.drive.hold)

    def test_autonomous_rover_sees_around_a_corner_and_stops_in_preview(self):
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        x = y = yaw = 0.
        for step in range(1600):
            now = self.now + step * .05
            self.drive.odom = (x, y, yaw)
            self.drive.odom_at = now
            if step % 2 == 0:
                ranges = room_scan(x, y, yaw)
                self.lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90],
                                   left=ranges[135], ranges_mm=ranges)
                self.lidar.sample_at = now
            if step == 0:
                self.mapping.start("phone", now, mode="auto")
                self.assertNotIn((21, 45), self.mapping.grid.cells)
                self.drive.operator_ready = True
            self.mapping.keep("phone", now)
            self.mapping.tick(now)
            if self.mapping.phase != "running":
                break
            if self.drive.hold:
                direction = self.drive.hold[1]
                if direction == "forward":
                    x += 5 * math.cos(yaw)
                    y += 5 * math.sin(yaw)
                else:
                    yaw += .03 if direction == "left" else -.03
        self.assertEqual(self.mapping.phase, "preview")
        self.assertGreater(x, 0)
        self.assertLess(self.mapping.grid.cells[21, 45], 0)
        self.assertIsNone(self.drive.hold)

    def test_failed_and_retried_save_only_changes_the_selected_map_once(self):
        store = self.mapping.store
        store.save("first", "一楼", self.mapping.grid)
        store.save("second", "二楼", self.mapping.grid)
        original, other = store.read("first"), store.read("second")
        self.observe((250, 0, 0))
        self.mapping.tick(self.now)
        with closing(store.connection()) as db:
            db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON map_saves "
                       "BEGIN SELECT RAISE(ABORT, 'cannot finish save'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            store.save("rescan", "一楼", self.mapping.grid, target="first")
        self.assertEqual(store.read("first"), original)
        with closing(store.connection()) as db:
            db.execute("DROP TRIGGER reject_receipt")
        store.save("rescan", "一楼", self.mapping.grid, target="first")
        saved = store.read("first")
        self.assertNotEqual(saved["image"], original["image"])
        store.rename("first", "一层")
        self.observe((500, 0, 0))
        self.mapping.tick(self.now)
        store.save("rescan", "一楼", self.mapping.grid, target="first")
        self.assertEqual(store.read("first"), {**saved, "name":"一层"})
        self.assertEqual(store.read("second"), other)
        store.delete("first")
        store.save("first", "一楼", self.mapping.grid)
        self.assertEqual(store.entries(), [{"id":"second", "name":"二楼"}])
