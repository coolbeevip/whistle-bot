# SPDX-License-Identifier: Apache-2.0
import asyncio
import math
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest
from threading import Event
from unittest.mock import patch
from collections import deque

from chassis import Chassis, DEFAULTS
from exploration import Explorer
from lidar import CAMERA_MAST_BINS, Lidar
from mapping import Grid, Mapping, MapStore
from room_course import CORRIDOR, HOUSE, HOUSE_ROOMS, ROOM, room_scan


class MappingTests(unittest.TestCase):
    def test_lookahead_stops_for_a_new_obstacle_and_waits_for_a_missing_ray(self):
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-10, 15) for y in range(-10, 11)}
        ranges = [1000] * 180
        explorer = Explorer(100, 50)
        explorer.path = deque([(1, 0), (2, 0), (3, 0), (4, 0), (5, 0)])
        ranges[0] = 0
        self.assertEqual(explorer.direction(grid, ranges, 0), "wait")
        ranges[0] = 1000
        self.assertEqual(explorer.direction(grid, ranges, .15), "forward")
        self.assertEqual(explorer.path[0], (5, 0))
        grid.cells[2, 2] = 3
        self.assertEqual(explorer.direction(grid, ranges, .3), "wait")
        self.assertFalse(explorer.path)

    def test_persistent_missing_beam_selects_an_observed_detour(self):
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-12, 13) for y in range(-12, 13)}
        ranges = [1500] * 180
        ranges[1] = 0
        explorer = Explorer(200, 50)
        explorer.path = deque([(8, 0)])
        self.assertEqual(explorer.direction(grid, ranges, 0), "wait")
        self.assertEqual(explorer.direction(grid, ranges, .65), "wait")
        tx, ty = explorer.path[0]
        self.assertGreater(tx, 0)
        self.assertNotEqual(ty, 0)
        self.assertIn(explorer.direction(grid, ranges, .7), ("right", "left"))
        yaw = math.atan2(ty, tx)
        grid.pose = (0, 0, yaw)
        grid.revision += 1
        rotated = [1500] * 180
        rotated[(1 + round(math.degrees(yaw)/2)) % 180] = 0
        self.assertEqual(explorer.direction(grid, rotated, .9), "forward")
        rotated[0] = 230
        with self.assertRaisesRegex(ValueError, "前方障碍物过近"):
            explorer.direction(grid, rotated, .95)

    def test_detours_use_distinct_observed_bearings_at_the_same_location(self):
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-12, 13) for y in range(-12, 13)}
        explorer = Explorer(200, 50)
        ranges = [1800]*180
        ranges[0] = 0
        first = explorer.alternate_waypoint(grid, ranges, (8, 0))
        heading = math.atan2(first[1], first[0])
        explorer.detour_headings.append(heading)
        second = explorer.alternate_waypoint(grid, ranges, (8, 0))
        self.assertGreater(abs(math.remainder(math.atan2(second[1], second[0])-heading, math.tau)), .32)
        self.assertIsNone(explorer.alternate_waypoint(grid, [0]*180, (8, 0)))

    def test_curved_forward_uses_both_wheels_and_keeps_the_active_hold(self):
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-15, 16) for y in range(-15, 16)}
        explorer = Explorer(100, 50)
        explorer.path = deque([(8, 3)])
        self.drive.calibrated = True
        self.drive.manual_max = 100
        for yaw in (0, .5):
            grid.pose = (0, 0, yaw)
            direction = explorer.direction(grid, [1500]*180, self.now, self.now, track_mm=200)
            self.assertEqual(direction, "forward")
            settings = dict(DEFAULTS, speed_mm_s=100, wheel_bias=explorer.wheel_bias)
            if not self.drive.hold:
                self.assertEqual(self.drive.press("phone", direction, settings), "requested")
                hold = self.drive.hold
                self.assertLess(self.drive.command["left_mm_s"], self.drive.command["right_mm_s"])
            else:
                self.drive.keep("phone", direction, settings)
                self.assertIs(self.drive.hold, hold)
                self.assertGreater(self.drive.command["left_mm_s"], self.drive.command["right_mm_s"])
            speeds = [self.drive.command[k] for k in ("left_mm_s", "right_mm_s")]
            self.assertGreater(min(speeds), 0)
            self.assertLessEqual(max(speeds), 100)

    def test_arc_requires_side_visibility_and_clearance_outside_the_straight_line(self):
        grid = Grid((0, 0, .5))
        grid.cells = {(x, y): -4 for x in range(-15, 16) for y in range(-15, 16)}
        explorer = Explorer(100, 50)
        target = (8, 0)
        ranges = [1500]*180
        self.assertEqual(explorer.steering(grid, ranges, target, -.5, 200, 0), "forward")
        ranges[12] = 0
        self.assertEqual(explorer.steering(grid, ranges, target, -.5, 200, 0), "right")
        ranges[12] = 1500
        explorer.aligning = False
        grid.cells[4, 3] = 3
        self.assertTrue(explorer.clear_leg(grid.cells, (0, 0), target, 0))
        self.assertEqual(explorer.steering(grid, ranges, target, -.5, 200, 0), "right")

    def test_adaptive_speed_obeys_cap_visibility_turn_and_stopping_distance(self):
        e = Explorer(200, 50)
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-10, 15) for y in range(-10, 11)}
        ranges = [1800]*180
        e.path = deque([(9, 0)])
        for step in range(30):
            now = step*.05
            self.assertEqual(e.direction(grid, ranges, now, now, 200, 150), "forward")
        self.assertEqual(e.forward_mm_s, 150)
        self.assertEqual(e.direction(grid, ranges, 1.50, 1.50, 200, 100), "forward")
        self.assertEqual(e.forward_mm_s, 100)
        ranges[0] = 325  # Too close for the previous 150 mm/s, despite the lowered cap.
        with self.assertRaisesRegex(ValueError, "前方障碍物过近"):
            e.direction(grid, ranges, 1.55, 1.55, 200, 100)
        ranges[0] = 400
        self.assertLess(e.travel_speed(ranges, 450, 0, 150), 100)
        ranges[0] = 1800
        self.assertLessEqual(e.travel_speed(ranges, 450, .25, 150), 100)
        ranges[45] = 320
        self.assertLess(e.travel_speed(ranges, 450, 0, 150), 100)
        ranges[7:53] = [0]*46
        self.assertLess(e.travel_speed(ranges, 450, 0, 150), 100)

    def test_speed_cap_belongs_to_current_auto_draft(self):
        m = self.mapping
        with self.assertRaises(ValueError):
            m.set_speed_cap("phone", m.key, 150)
        m.stop("preview", "")
        m.discard(m.key)
        m.start("phone", self.now, mode="auto")
        for client, key, speed in (("other", m.key, 150), ("phone", "obsolete", 120), ("phone", m.key, 999)):
            with self.assertRaises(ValueError):
                m.set_speed_cap(client, key, speed)
        m.set_speed_cap("phone", m.key, 120)
        m.stop("paused", "user")
        restored = Mapping(self.drive, self.lidar)
        restored.store = m.store
        restored.restore()
        self.assertEqual(restored.speed_cap, 120)
        m.start("phone", self.now, resume=True)
        self.assertEqual(m.speed_cap, 120)
        m.stop("preview", "")
        m.discard(m.key)
        m.start("phone", self.now, mode="auto")
        self.assertEqual(m.speed_cap, 100)

    def test_recent_front_ray_can_fill_only_a_short_stationary_dropout(self):
        grid = Grid((0, 0, 0))
        explorer = Explorer(200, 50)
        ranges = [900] * 180
        self.assertTrue(explorer.front_clear(grid, ranges, 1, 1))
        grid.revision += 1
        ranges[0] = 0
        self.assertTrue(explorer.front_clear(grid, ranges, 1.1, 1.1))
        grid.pose = (.3, 0, 0)
        self.assertFalse(explorer.front_clear(grid, ranges, 1.2, 1.1))
        grid.pose = (0, 0, 0)
        self.assertFalse(explorer.front_clear(grid, ranges, 1.4, 1.4))
        ranges[0] = 210
        with self.assertRaises(ValueError):
            explorer.front_clear(grid, ranges, 1.45, 1.45)

    def test_route_leaves_braking_room_near_a_wall(self):
        explorer = Explorer(200, 50)
        grid = Grid((0, 0, 0))
        grid.cells = {(x, y): -4 for x in range(-12, 13) for y in range(-12, 13)}
        for y in range(-12, 13):
            grid.cells[7, y] = 3
        explorer.path = deque([(1, 0), (2, 0)])
        self.assertEqual(explorer.direction(grid, [1000]*180, 0), "wait")
        self.assertFalse(explorer.path)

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

    def test_mast_shadow_stays_unknown_until_seen_from_another_angle(self):
        grid = Grid((0, 0, 0))
        ranges = [1500] * 180
        for index in CAMERA_MAST_BINS:
            ranges[index] = 0
        shadow = (-7, -1)
        grid.scan((0, 0, 0), ranges, CAMERA_MAST_BINS)
        self.assertNotIn(shadow, grid.cells)
        self.assertLess(grid.cells[-7, 0], 0)
        grid.scan((0, 0, math.pi / 2), ranges, CAMERA_MAST_BINS)
        self.assertLess(grid.cells[shadow], 0)
        grid.cells[shadow] = 3
        grid.scan((0, 0, 0), ranges, CAMERA_MAST_BINS)
        self.assertEqual(grid.cells[shadow], 3)

    def test_auto_neutralizes_during_an_encoder_gap_and_keeps_the_draft(self):
        m = self.mapping
        m.stop("preview", "")
        m.discard(m.key)
        ranges = room_scan(0, 0, 0)
        self.lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90],
                           left=ranges[135], ranges_mm=ranges)
        m.start("phone", self.now, mode="auto")
        self.drive.operator_ready = True
        self.drive.press("phone", "forward", DEFAULTS)
        key, revision = m.key, m.grid.revision
        self.drive.odom_at = self.now - .5
        m.tick(self.now)
        self.assertIsNone(self.drive.hold)
        self.assertEqual((m.phase, m.grid.revision), ("running", revision))
        self.drive.odom_at = self.lidar.scan_started_at = self.lidar.sample_at = self.now + .25
        m.tick(self.now + .25)
        self.assertEqual((m.key, m.phase, m.awaiting_scan), (key, "running", False))
        self.assertGreater(m.grid.revision, revision)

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

    def test_resume_after_rehandshake_requires_matching_odometry_origin(self):
        status = dict(driver_online=True, settled=True, boot_id=17, cal_revision=4,
                      wheel_odom=dict(x_mm=0, y_mm=0, yaw_rad=0, frame=1))
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        self.drive.session = 7
        self.drive.dispatch(status)
        self.mapping.start("phone", time.monotonic(), mode="auto")
        key = self.mapping.key
        self.drive.clear_session()
        self.mapping.tick(time.monotonic())
        self.assertEqual(self.mapping.phase, "paused")
        self.drive.session = 8
        self.drive.dispatch(status)
        self.mapping.start("phone", time.monotonic(), resume=True)
        self.assertEqual((self.mapping.phase, self.mapping.key), ("running", key))
        self.mapping.stop("paused", "")
        for changed in (dict(boot_id=18), dict(cal_revision=5),
                        dict(wheel_odom={**status["wheel_odom"], "frame":2})):
            self.drive.dispatch({**status, **changed})
            with self.assertRaisesRegex(ValueError, "未能对齐草稿"):
                self.mapping.start("phone", time.monotonic(), resume=True)
            self.assertIsNone(self.drive.operator)

    def test_legacy_odometry_cannot_prove_continuity_across_sessions(self):
        status = dict(driver_online=True, settled=True, boot_id=17, cal_revision=4,
                      wheel_odom=dict(x_mm=0, y_mm=0, yaw_rad=0))
        self.drive.session = 7
        self.drive.dispatch(status)
        original = self.drive.odom_frame
        self.drive.session = 8
        self.drive.dispatch(status)
        self.assertNotEqual(self.drive.odom_frame, original)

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
            if self.mapping.phase == "paused":
                break
        self.assertEqual(self.mapping.phase, "paused")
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
        self.mapping.explorer.path = deque([(5, 0)])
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
        ranges[:46] = [0]*46
        ranges[-45:] = [0]*45
        self.lidar.publish(front=1000, right=1000, rear=1000, left=1000, ranges_mm=ranges)
        self.mapping.start("phone", self.now, resume=True)
        self.drive.operator_ready = True
        self.mapping.explorer.path = deque([(5, 0)])
        for step in range(200):
            now = self.now + step * .05
            self.drive.odom_at = self.lidar.scan_started_at = self.lidar.sample_at = now
            self.mapping.keep("phone", now)
            self.mapping.tick(now)
            self.assertNotEqual(self.drive.hold, ("phone", "forward"))
            if self.mapping.phase == "paused":
                break
        self.assertIn("前方持续缺少雷达测距", self.mapping.reason)
        self.assertIsNone(self.drive.hold)

    def simulate_course(self, walls, steps):
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        self.drive.calibrated = True
        self.drive.manual_max = 150
        self.drive.track_mm = 200
        x = y = yaw = 0.
        for step in range(steps):
            now = self.now + step * .05
            self.drive.odom = (x, y, yaw)
            self.drive.odom_at = now
            if step % 2 == 0:
                ranges = room_scan(x, y, yaw, walls)
                self.lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90],
                                   left=ranges[135], ranges_mm=ranges)
                self.lidar.scan_started_at = self.lidar.sample_at = now
            if step == 0:
                self.mapping.start("phone", now, mode="auto")
                self.drive.operator_ready = True
            self.mapping.keep("phone", now)
            self.mapping.tick(now)
            yield step, x, y
            if self.mapping.phase != "running":
                return
            if self.drive.hold:
                left = self.drive.command["left_mm_s"]
                right = self.drive.command["right_mm_s"]
                angle = (right-left)*.05/self.drive.track_mm
                distance = (left+right)*.025
                x += distance * math.cos(yaw+angle/2)
                y += distance * math.sin(yaw+angle/2)
                yaw += angle

    def test_autonomous_rover_sees_around_a_corner_and_waits_for_the_operator(self):
        for step, x, _ in self.simulate_course(ROOM, 1600):
            if step == 0:
                self.assertNotIn((21, 45), self.mapping.grid.cells)
        self.assertEqual(self.mapping.phase, "paused")
        self.assertGreater(x, 0)
        self.assertLess(self.mapping.grid.cells[21, 45], 0)
        self.assertIsNone(self.drive.hold)

    def test_house_exploration_outlines_all_three_rooms(self):
        walls = {}
        for room, segments in HOUSE_ROOMS.items():
            walls[room] = {(edge//50, step//50) if axis == 0 else (step//50, edge//50)
                           for axis, edge, low, high in segments for step in range(low, high+1, 100)
                           # Cabinet occludes this part of the living room wall.
                           if not (axis == 1 and edge == -1000 and 1200 <= step <= 2000)}
        for step, _, _ in self.simulate_course(HOUSE, 2001):
            if step % 20 == 0:
                cells = self.mapping.grid.cells
                def observed(x, y):
                    return any(cells.get((x+dx, y+dy), 0) > 0
                               for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)))
                if all(sum(observed(x, y) for x, y in points) >= .9*len(points)
                       for points in walls.values()):
                    return
        self.fail("Did not map 90% of each room's visible outline within 100 simulated seconds")

    def test_resumed_exploration_maps_a_corridor_for_a_full_minute(self):
        moving = False
        stops = 0
        for step, x, y in self.simulate_course(CORRIDOR, 1241):
            if step == 0:
                key = self.mapping.key
                initial = len(self.mapping.grid.cells)
                self.mapping.stop("paused", "已暂停")
                self.mapping.start("phone", self.now, resume=True)
                self.drive.operator_ready = True
            self.assertEqual((self.mapping.phase, self.mapping.key), ("running", key))
            if moving and not self.drive.hold:
                stops += 1
            moving = bool(self.drive.hold)
        self.assertLess(stops, 10)
        self.assertEqual(step, 1240)
        self.assertGreater(math.hypot(x, y), 1500)
        self.assertGreater(len(self.mapping.grid.cells), initial + 100)

    def test_discard_only_releases_the_finished_draft(self):
        m = self.mapping
        m.store.save("existing", "客厅", m.grid)
        saved = m.store.read("existing")
        key = m.key
        with self.assertRaises(ValueError):
            m.discard(key)
        self.assertEqual(m.phase, "running")
        m.stop("preview", "")
        with self.assertRaises(ValueError):
            m.discard("old")
        self.assertEqual(m.key, key)
        m.discard(key)
        self.assertEqual((m.phase, m.grid, m.key), ("idle", None, None))
        self.assertEqual(m.store.entries(), [{"id": "existing", "name": "客厅"}])
        self.assertEqual(m.store.read("existing"), saved)
        self.assertFalse(m.store.was_saved(key))
        m.start("phone", self.now)
        m.stop("preview", "")
        with self.assertRaises(ValueError):
            m.discard(key)
        self.assertIsNotNone(m.grid)

    def test_reset_restart_and_legacy_map_continue_in_same_map_coordinates(self):
        m = self.mapping
        m.stop("preview", "")
        m.discard(m.key)
        raw = (810, -415, .35)
        ranges = room_scan(0, 0, raw[2])
        self.lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90],
                           left=ranges[135], ranges_mm=ranges)
        self.drive.odom = raw
        m.start("phone", self.now)
        key = m.key
        self.drive.odom_frame = ("odom", 45, 5, 2)
        self.drive.odom = (5, 6, -.75)
        m.tick(self.now)
        self.assertEqual((m.phase, m.key, self.drive.operator), ("paused", key, None))
        m.start("phone", self.now, resume=True)
        self.assertLess(math.dist(m.grid.pose[:2], (0, 0)), .2)
        self.assertAlmostEqual(m.grid.pose[2], raw[2], places=2)
        m.grid.add_point(dict(x=0, y=0, name="房门"))
        m.stop("paused", "控制连接中断")
        recovered = Mapping(self.drive, self.lidar)
        recovered.store = m.store
        recovered.restore()
        self.assertEqual((recovered.key, recovered.phase, recovered.owner), (key, "paused", None))
        recovered.start("phone", self.now, resume=True)
        recovered.stop("preview", "")
        recovered.save(key, "1")
        self.assertIsNone(m.store.load_draft())
        with closing(m.store.connection()) as db, db:
            import json
            image = m.store.read(key)["image"]
            del image["reference"]
            db.execute("UPDATE maps SET image=? WHERE id=?", (json.dumps(image), key))
        original = m.store.read(key)
        recovered.start("phone", self.now, source=key)
        self.assertEqual(recovered.grid.points, original["image"]["points"])
        self.assertEqual(recovered.phase, "running")
        recovered.stop("preview", "")
        recovered.discard(recovered.key)
        self.assertEqual(m.store.read(key), original)
        self.assertIsNone(m.store.load_draft())

    def test_unrelated_scan_preserves_last_registered_pose_and_points(self):
        grid = Grid((0, 0, 0))
        grid.scan((0, 0, 0), room_scan(0, 0, 0))
        grid.add_point(dict(x=0, y=0, name="起点"))
        before = grid.snapshot()
        self.assertFalse(grid.relocalize((400, -900, 1.2), [4000]*180, ()))
        self.assertEqual(grid.snapshot(), before)
        self.assertEqual(grid.matcher.raw, (0, 0, 0))

    def test_return_home_after_carry_restart_and_saved_map_extension(self):
        m = self.mapping
        m.stop("preview", "")
        m.discard(m.key)
        def observe_at(raw, scan):
            self.lidar.publish(front=scan[0], right=scan[45], rear=scan[90], left=scan[135], ranges_mm=scan)
            self.now = time.monotonic()
            self.drive.odom, self.drive.odom_at = raw, self.now

        yaw = .35
        start = room_scan(0, 0, yaw)
        observe_at((810, -415, yaw), start)
        m.start("phone", self.now, mode="auto")
        key, home = m.key, m.grid.home
        self.assertEqual(home["pose"], (0, 0, yaw))
        for x in range(100, 801, 100):
            observe_at((810+x, -415, yaw), room_scan(x, 0, yaw))
            m.tick(self.now)
        self.assertGreater(m.grid.pose[0], 14)
        m.stop("paused", "")
        before = m.grid.snapshot()
        observe_at(self.drive.odom, [4000]*180)
        with self.assertRaisesRegex(ValueError, "雷达未对齐 Home"):
            m.start("phone", self.now, resume=True, at_home=True)
        self.assertEqual((m.phase, m.grid.snapshot(), self.drive.operator), ("paused", before, None))
        # Carrying the rover back leaves encoder readings and the odometry frame unchanged.
        observe_at(self.drive.odom, start)
        m.start("phone", self.now, resume=True, at_home=True)
        self.assertEqual((m.key, m.mode), (key, "auto"))
        self.assertLess(math.hypot(*m.grid.pose[:2]), .2)
        self.assertAlmostEqual(m.grid.pose[2], yaw, places=2)
        m.stop("paused", "")
        restored = Mapping(self.drive, self.lidar)
        restored.store = m.store
        restored.restore()
        observe_at((0, 0, 0), start)
        restored.start("phone", self.now, resume=True, at_home=True)
        restored.stop("preview", "")
        restored.save(key, "客厅")
        restored.start("phone", self.now, source=key, at_home=True)
        self.assertEqual(list(restored.grid.home["pose"]), list(home["pose"]))
        self.assertLess(math.hypot(*restored.grid.pose[:2]), .2)

    def test_named_points_persist_and_require_known_free_cells(self):
        store = self.mapping.store
        store.save("first", "客厅", self.mapping.grid)
        store.mark("first", dict(name=" 沙发 ", x=8, y=0))
        point, = store.read("first")["image"]["points"]
        self.assertEqual((point["name"], point["x"], point["y"]), ("沙发", 8, 0))
        for p in (dict(name="沙发", x=0, y=0), dict(name="墙", x=20, y=0),
                  dict(name="未知", x=-100, y=-50), dict(name=" ", x=8, y=0)):
            with self.assertRaises(ValueError):
                store.mark("first", p)
        self.assertEqual(store.read("first")["image"]["points"], [point])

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

class CheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_disk_does_not_hold_control_or_resurrect_discarded_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            m = Mapping(Chassis(lambda *_: None), Lidar(), background_scans=True)
            m.store = MapStore(directory)
            m.grid = Grid((0, 0, 0))
            m.grid.scan((0, 0, 0), room_scan(0, 0, 0))
            m.phase, m.key = "running", "slow-draft"
            m.owner = m.drive.operator = "phone"
            writing, allow_write = Event(), Event()
            write = m.store.checkpoint
            def slow_checkpoint(*args):
                writing.set()
                if not allow_write.wait(3):
                    raise TimeoutError()
                write(*args)
            try:
                with patch.object(m.store, "checkpoint", side_effect=slow_checkpoint):
                    m.checkpoint()
                    self.assertTrue(await asyncio.to_thread(writing.wait, 1))
                    m.stop("preview", "")
                    self.assertIsNone(m.drive.operator)
                    self.assertEqual(m.phase, "preview")
                    self.assertFalse(m.last_write.done())
                    allow_write.set()
                    m.discard("slow-draft")
                self.assertIsNone(m.store.load_draft())
            finally:
                allow_write.set()
                m.writer.shutdown()
