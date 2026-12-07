# SPDX-License-Identifier: Apache-2.0
import asyncio
import base64
import math
import time
import unittest
from unittest.mock import Mock

import numpy as np

from chassis import Chassis
from lidar import Lidar
from mapping import grayscale_png, Grid
from map_navigation import FloorMap, Navigator, SavedMapPosition, turn_block_reason
from room_course import ROOM, room_scan


def floor_image(pixels):
    h, w = pixels.shape
    return dict(
        width=w,
        height=h,
        left=0,
        top=h - 1,
        cell_mm=50,
        pose=(10, 10, 0),
        png=base64.b64encode(grayscale_png(w, h, pixels.tobytes())).decode(),
    )


class FloorMapTest(unittest.TestCase):
    def test_turn_clearance_is_about_axle_and_checks_translation_on_curves(self):
        lidar = Lidar()

        def check(i, mm, speed=0, track=120):
            ranges = [1000] * 180
            ranges[i] = mm
            sectors = dict.fromkeys(("front", "right", "rear", "left"), 1000)
            sectors[("front", "right", "rear", "left")[((2 * i + 45) // 90) % 4]] = mm
            lidar.publish(**sectors, ranges_mm=ranges)
            return turn_block_reason(lidar, lidar.sample_at, speed, track)

        self.assertEqual(check(53, 240), "")
        self.assertEqual(check(53, 240, 100), "")
        self.assertIn("障碍物", check(90, 240))  # Same range behind the scanner, closer to the axle.
        self.assertIn("障碍物", check(90, 295))  # Rear wall just within the 30 mm swept margin.
        self.assertEqual(check(90, 306), "")
        self.assertEqual(check(0, 125), "")
        self.assertIn("障碍物", check(0, 125, 100))
        self.assertIn("等待", turn_block_reason(lidar, lidar.sample_at + 1))
        lidar.sectors["rear"] = None
        self.assertIn("缺少", turn_block_reason(lidar, lidar.sample_at))

    def test_route_inflates_walls_and_unknown_and_cannot_cut_corners(self):
        pixels = np.full((46, 50), 240, np.uint8)
        pixels[12:, 24] = 45
        pixels[:2, :] = 166
        floor = FloorMap(floor_image(pixels))
        start, goal = (10, 10), (39, 10)
        path = floor.route(start, goal)
        self.assertGreater(len(path), 1)
        self.assertEqual(path[-1], goal)
        for a, b in zip([start] + path, path):
            self.assertTrue(floor.segment(a, b))
        for target in ((24, 10), (22, 10), (5, 44), (-1, 0)):
            with self.assertRaises(ValueError):
                floor.route(start, target)
        pixels[:12, 24] = 166
        with self.assertRaisesRegex(ValueError, "没有可通行"):
            FloorMap(floor_image(pixels)).route(start, goal)

    def test_localization_away_from_stored_pose(self):
        grid = Grid((0, 0, 0))
        for x in range(0, 701, 100):
            grid.scan((x, 0, 0), room_scan(x, 0, 0))
        floor = FloorMap(grid.snapshot())
        pose = floor.locate(room_scan(-200, 150, 0.8), ())
        self.assertLess(math.dist(pose[:2], (-4, 3)), 2)
        self.assertLess(abs(math.remainder(pose[2] - 0.8, math.tau)), 0.1)

    def test_temporary_barrier_blocks_passage_and_goal_without_changing_saved_map(self):
        floor = FloorMap(floor_image(np.full((30, 55), 240, np.uint8)))
        start, goal = (10, 15), (45, 15)
        for hits in ({(27, y) for y in range(30)}, {goal}):
            with self.assertRaisesRegex(ValueError, "绕行路线"):
                Navigator.plan(floor, (*start, 0), goal, hits)
            self.assertEqual(floor.route(start, goal), [goal])


class NavigationStopTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.drive = Chassis(lambda *_: None)
        self.drive.online = self.drive.settled = True
        self.drive.odom, self.drive.odom_frame = (0, 0, 0), (1, 1, 1)
        self.lidar = Lidar()
        self.ranges = room_scan(0, 0, 0)
        grid = Grid(self.drive.odom)
        grid.scan(self.drive.odom, self.ranges)
        self.store = Mock()
        self.store.read.return_value = dict(image={**grid.snapshot(), "reference": self.ranges})
        self.nav = Navigator(self.drive, self.lidar, self.store)

    def sensors(self, front=900):
        self.drive.odom_at = time.monotonic()
        self.lidar.publish(front=front, left=1000, right=900, rear=800, ranges_mm=self.ranges)

    async def running(self):
        self.sensors()
        self.nav.start("phone", "room", (7, 0), time.monotonic())
        self.drive.operator_ready = True
        await self.nav.worker
        self.nav.tick(time.monotonic())
        self.assertIsNone(self.drive.hold)
        self.sensors()
        self.nav.tick(time.monotonic())
        self.assertEqual(self.drive.hold, ("phone", "forward"))

    async def test_obstacle_stops_even_if_idle_map_remains_open(self):
        await self.running()
        self.sensors(front=290)
        self.nav.tick(time.monotonic())
        self.assertIn("障碍", self.nav.message)
        self.assertIsNone(self.drive.hold)
        self.assertIsNone(self.drive.operator)
        self.store.save.assert_not_called()

    async def test_bad_scan_brakes_then_replans_same_goal_from_two_fresh_scans(self):
        await self.running()
        now = time.monotonic() + 0.26
        self.drive.odom_at = now
        self.lidar.ranges = [7500] * 180
        self.lidar.scan_started_at = self.lidar.sample_at = now
        self.nav.tick(now)
        self.assertEqual(self.nav.phase, "recovering")
        self.assertIsNone(self.drive.hold)
        self.drive.settled = False
        self.nav.tick(now + 0.02)
        self.assertIsNone(self.nav.worker)
        self.drive.settled = True
        self.lidar.ranges = self.ranges
        self.lidar.scan_started_at = self.lidar.sample_at = self.drive.odom_at = now + 0.25
        self.nav.tick(now + 0.25)
        await self.nav.worker
        self.nav.tick(now + 0.26)
        self.assertEqual(self.nav.phase, "localizing")
        self.assertIsNone(self.drive.hold)
        self.lidar.scan_started_at = self.lidar.sample_at = self.drive.odom_at = now + 0.4
        self.nav.tick(now + 0.4)
        self.assertEqual(self.nav.goal, (7, 0))
        self.assertEqual(self.drive.hold, ("phone", "forward"))

    async def test_moving_uses_scan_nearest_encoder_time(self):
        await self.running()
        now = time.monotonic() + 0.22
        self.drive.settled = False
        self.drive.odom_at = now - 0.26
        self.lidar.scan_started_at = self.lidar.sample_at = now
        self.nav.tick(now)
        self.drive.odom_at = now + 0.01
        self.lidar.ranges = [7500] * 180
        self.lidar.scan_started_at = self.lidar.sample_at = now + 0.22
        self.nav.tick(now + 0.22)
        self.assertEqual(self.nav.last_scan, now)
        self.assertEqual(self.nav.phase, "moving")

    async def test_small_bearing_change_steers_under_existing_lease(self):
        await self.running()
        self.drive.track_mm, self.drive.manual_max, self.drive.calibrated = 250, 200, True
        self.nav.path = [(7, 3)]
        self.nav.tick(time.monotonic())
        self.assertEqual(self.drive.hold, ("phone", "forward"))
        self.assertLess(self.drive.command["left_mm_s"], self.drive.command["right_mm_s"])
        self.assertLessEqual(self.drive.command["right_mm_s"], 100)

    async def test_timeout_and_frame_change_release_drive(self):
        await self.running()
        self.nav.keep("other", self.nav.deadline - 0.01)
        self.nav.tick(self.nav.deadline + 0.01)
        self.assertIsNone(self.drive.hold)
        await self.running()
        self.drive.odom_frame = (2, 1, 1)
        self.nav.tick(time.monotonic())
        self.assertIsNone(self.drive.operator)

    async def stop_for_box(self):
        await self.running()
        now = time.monotonic() + 0.25
        scan = self.ranges.copy()
        for i in range(-4, 5):
            scan[i] = 520
        self.drive.odom_at = self.lidar.scan_started_at = self.lidar.sample_at = now
        self.lidar.ranges = scan
        self.nav.tick(now)
        self.assertEqual(self.nav.phase, "detour")
        self.assertIsNone(self.drive.hold)
        return now

    async def test_removed_obstruction_can_resume_after_fresh_stopped_scan(self):
        now = await self.stop_for_box()
        self.nav.tick(now + 0.15)
        self.assertIsNone(self.drive.hold)
        self.lidar.ranges = self.ranges
        self.drive.odom_at = self.lidar.scan_started_at = self.lidar.sample_at = now + 0.25
        self.nav.tick(now + 0.25)
        self.assertEqual(self.drive.hold, ("phone", "forward"))
        self.assertFalse(self.nav.obstacles)

    async def test_sudden_close_return_brakes_before_next_odometry_sample(self):
        await self.running()
        now = time.monotonic() + 0.03
        self.drive.settled = False
        scan = self.ranges.copy()
        scan[0] = 290
        self.lidar.publish(front=290, left=800, right=800, rear=800, ranges_mm=scan)
        self.nav.tick(now)
        self.assertEqual(self.nav.phase, "detour")
        self.assertIsNone(self.drive.hold)
        self.drive.settled = True
        self.drive.odom_at = self.lidar.sample_at = self.lidar.scan_started_at = now + 0.25
        self.nav.tick(now + 0.25)
        await asyncio.wait([self.nav.worker])
        self.nav.tick(now + 0.26)
        self.assertIn("障碍物", self.nav.message)
        self.assertEqual(self.nav.phase, "stopped")
        self.assertIsNone(self.drive.operator)

    async def test_expired_lease_cancels_detour_before_motion(self):
        now = await self.stop_for_box()
        self.drive.odom_at = self.lidar.scan_started_at = self.lidar.sample_at = now + 0.25
        self.nav.tick(now + 0.25)
        worker = self.nav.worker
        self.assertIsNotNone(worker)
        self.nav.tick(self.nav.deadline + 0.01)
        await asyncio.sleep(0)
        self.assertTrue(worker.cancelled())
        self.assertIsNone(self.drive.operator)
        self.assertIsNone(self.drive.hold)

    async def test_cancel_during_plan_never_starts_motion(self):
        self.sensors()
        self.nav.start("phone", "room", (7, 0), time.monotonic())
        self.nav.stop("已取消导航")
        await asyncio.sleep(0.01)
        self.nav.tick(time.monotonic())
        self.assertIsNone(self.drive.hold)
        self.assertIsNone(self.drive.operator)

    async def test_carry_to_home_at_new_heading_without_wheel_motion(self):
        grid = Grid((0, 0, 0))
        grid.capture_home(self.ranges, ())
        for x in range(0, 701, 100):
            grid.scan((x, 0, 0), room_scan(x, 0, 0))
        self.store.read.return_value = dict(image=grid.snapshot())
        view = SavedMapPosition(self.store, "room")
        now = time.monotonic()

        def update(scan):
            nonlocal now
            now += 0.18
            self.lidar.ranges = scan
            self.lidar.scan_started_at = self.lidar.sample_at = now
            return view.update(self.drive, self.lidar, now, False)

        before = room_scan(700, 0, 0)
        home = room_scan(0, 0, math.pi / 2)
        self.assertIsNone(update(before)["pose"])
        await view.task
        self.assertGreater(update(before)["pose"][0], 10)
        self.assertIsNone(update(home)["pose"])
        await view.task
        located = update(home)
        self.assertIn("Home", located["message"])
        x, y, yaw = located["pose"]
        self.assertLess(math.hypot(x, y), 1)
        self.assertAlmostEqual(yaw, math.pi / 2, delta=0.06)
        self.assertIsNone(view.update(self.drive, self.lidar, now + 1, False)["pose"])
        self.assertIsNone(self.drive.operator)

    async def test_drives_around_corner_to_selected_point(self):
        # The inner wall hides the goal. Simulated laser/encoder measurements come
        # from the physical room geometry, independently of the planner's grid.
        pixels = np.full((74, 57), 166, np.uint8)
        for row, col in np.ndindex(pixels.shape):
            x, y = (col - 26) * 50, (52 - row) * 50
            if -1200 <= x <= 1400 and -900 <= y <= 2500 and (x >= 650 or y <= 900):
                pixels[row, col] = 240
            if any(
                (x if axis == 0 else y) == edge and low <= (y if axis == 0 else x) <= high
                for axis, edge, low, high in ROOM
            ):
                pixels[row, col] = 45
        x, y, yaw = -750, 350, 0
        goal = (21, 35)
        await self.simulate(pixels, -26, 52, (x, y, yaw), goal, ROOM)

    async def test_drives_around_unmapped_box_to_original_goal(self):
        pixels = np.full((61, 91), 240, np.uint8)
        pixels[[0, -1], :] = pixels[:, [0, -1]] = 45
        walls = [(0, x, -1500, 1500) for x in (-1500, 3000)] + [(1, y, -1500, 3000) for y in (-1500, 1500)]
        box = [(0, x, -175, 175) for x in (950, 1200)] + [(1, y, 950, 1200) for y in (-175, 175)]
        await self.simulate(pixels, -30, 30, (0, 0, 0), (40, 0), walls, box)

    async def simulate(self, pixels, left, top, initial, goal, walls, box=()):
        x, y, yaw = initial
        image = dict(
            floor_image(pixels),
            left=left,
            top=top,
            pose=(x / 50, y / 50, yaw),
            reference=room_scan(x, y, yaw, walls),
        )
        self.store.read.return_value = dict(image=image)
        self.drive.odom = x, y, yaw
        self.ranges = image["reference"]
        self.sensors()
        now = time.monotonic()
        self.nav.start("phone", "room", goal, now)
        await self.nav.worker
        self.drive.operator_ready = True
        directions = set()
        detour = False
        for tick in range(1600):
            now += 0.05
            hold = self.drive.hold
            if hold:
                direction = hold[1]
                directions.add(direction)
                if direction == "forward":
                    x, y = x + 5 * math.cos(yaw), y + 5 * math.sin(yaw)
                else:
                    yaw += 0.022 if direction == "left" else -0.022
            if tick % 5 == 0:  # The ESP32 reports wheel odometry at 4 Hz.
                self.drive.odom, self.drive.odom_at, self.drive.settled = (x, y, yaw), now, not hold
            scan = room_scan(x, y, yaw, [*walls, *box])
            if box and 950 <= x <= 1200:
                self.assertGreater(abs(y), 175 + 300)
            sectors = [
                min(v for i in range(-22, 23) if (v := scan[(c + i) % 180])) for c in (0, 45, 90, 135)
            ]
            self.lidar.publish(
                front=sectors[0], right=sectors[1], rear=sectors[2], left=sectors[3], ranges_mm=scan
            )
            self.lidar.sample_at = self.lidar.scan_started_at = now
            self.nav.keep("phone", now)
            self.nav.tick(now)
            if self.nav.phase == "detour":
                detour = True
                self.assertIsNone(self.drive.hold)
                if self.nav.worker:
                    await self.nav.worker
            if not self.nav.owner:
                break
        self.assertEqual(self.nav.phase, "arrived", (self.nav.message, self.nav.pose, self.nav.path))
        self.assertLessEqual(math.dist((x / 50, y / 50), goal), 2)
        self.assertIn("forward", directions)
        self.assertTrue({"left", "right"} & directions)
        self.assertEqual(detour, bool(box))
