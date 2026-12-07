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

from chassis import Chassis, DEFAULTS
from lidar import CAMERA_MAST_BINS, Lidar
from mapping import Grid, Mapping, MapStore
from room_course import room_scan


class MappingTests(unittest.TestCase):
    def test_wheel_stall_preserves_draft_and_explains_motor_stop_after_lease_loss(self):
        self.drive.operator_ready = True
        self.drive.lease = 123
        self.drive.dispatch({"reason": "wheel_stalled"})
        self.drive.clear_session()
        self.mapping.tick(self.now)
        self.assertEqual(self.mapping.phase, "paused")
        self.assertIn("车轮堵转", self.mapping.reason)
        self.assertIsNotNone(self.mapping.grid)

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
                           ranges_mm=[1000, 1000] + [0]*42 + [500, 500] + [0]*134)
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
        self.assertIn("等待车轮里程计", self.mapping.reason)
        self.assertEqual(self.mapping.phase, "running")
        self.assertEqual(self.mapping.grid.snapshot(), before)
        self.observe((0, 0, 0))
        self.mapping.tick(self.now)
        self.assertEqual(self.mapping.reason, "")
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

    def test_late_wheel_feedback_requires_a_new_scan_and_fresh_press(self):
        m = self.mapping
        key = m.key
        before = m.grid.snapshot()
        self.drive.press("phone", "forward", DEFAULTS)
        self.drive.odom_at = self.now - .85
        m.tick(self.now)
        self.assertIsNone(self.drive.hold)
        self.drive.odom_at = self.now + .1
        m.tick(self.now + .1)
        self.assertTrue(m.reason)
        self.assertEqual(m.grid.snapshot(), before)
        self.lidar.sample_at = self.now + .2
        self.drive.settled = False
        m.tick(self.now + .2)
        self.assertTrue(m.reason)
        self.drive.settled = True
        m.tick(self.now + .25)
        self.assertEqual((m.reason, m.key, m.phase), ("", key, "running"))
        self.assertIsNone(self.drive.hold)

    def test_missing_one_encoder_report_keeps_manual_drive_without_smearing_the_map(self):
        m = self.mapping
        self.drive.press("phone", "forward", DEFAULTS)
        before = m.grid.revision
        self.drive.odom_at = self.now
        for step in (.2, .35, .52):
            self.lidar.scan_started_at = self.lidar.sample_at = self.now + step
            m.keep("phone", self.now + step)
            m.tick(self.now + step)
        self.assertEqual(m.grid.revision, before)
        self.assertEqual((m.reason, self.drive.hold), ("", ("phone", "forward")))
        self.drive.odom_at = self.now + .53
        self.drive.odom = (95, 0, 0)
        m.tick(self.now + .54)
        self.assertEqual(m.grid.revision, before + 1)
        self.assertAlmostEqual(m.grid.pose[0], 1.9)
        self.lidar.scan_started_at = self.lidar.sample_at = self.now + .6
        m.tick(self.now + .6)
        self.assertEqual(m.grid.revision, before + 1)

    def test_single_ray_needs_another_sweep_to_establish_a_thin_obstacle(self):
        g = Grid((0, 0, 0))
        ranges = [0]*180
        ranges[0] = 1000
        g.scan((0, 0, 0), ranges)
        self.assertNotIn((20, 0), g.cells)
        self.assertLess(g.cells[19, 0], 0)
        g.scan((0, 0, 0), ranges)
        self.assertGreater(g.cells[20, 0], 0)

    def test_legacy_preview_only_softens_tiny_islands_in_observed_free_space(self):
        g = Grid((0, 0, 0))
        g.bounds = (0, 0, 12, 8)
        g.cells = {(x, y): -4 for y in range(9) for x in range(13)}
        for point in [(2, 2), (5, 2), (6, 2), (2, 6), (3, 6), (4, 6), (12, 6)]:
            g.cells[point] = 6
        g.confirmed_returns = False
        store = self.mapping.store
        store.save("legacy", "房间", g)
        raw = store.read("legacy")
        preview = store.preview("legacy")
        pixels = Grid.image_pixels(preview["image"])
        self.assertEqual([pixels[6, x] for x in (2, 5, 6)], [192]*3)
        self.assertEqual([pixels[2, x] for x in (2, 3, 4, 12)], [45]*4)
        self.assertEqual(store.read("legacy"), raw)
        g.confirmed_returns = True
        g.image = None
        store.save("confirmed", "确认", g)
        self.assertEqual(store.preview("confirmed"), store.read("confirmed"))

    def test_old_automatic_draft_restores_as_manual_without_motion(self):
        m = self.mapping
        m.stop("paused", "")
        image = m.grid.snapshot()
        m.store.checkpoint(m.key, "auto", "paused", image, m.grid.last_ranges)
        recovered = Mapping(self.drive, self.lidar)
        recovered.store = m.store
        recovered.restore()
        self.assertEqual(recovered.grid.snapshot()["png"], image["png"])
        self.assertEqual(recovered.key, m.key)
        recovered.checkpoint()
        self.assertEqual(m.store.load_draft()[1]["mode"], "manual")
        self.assertIsNone(self.drive.hold)

    def test_scan_expiry_holds_the_draft_and_phone_timeout_pauses_it(self):
        key = self.mapping.key
        self.lidar.sample_at -= 2
        self.mapping.tick(self.now)
        self.assertIn("等待雷达扫描", self.mapping.reason)
        self.assertEqual(self.mapping.phase, "running")
        self.observe((0, 0, 0))
        self.mapping.tick(self.now)
        self.assertFalse(self.mapping.reason)
        self.mapping.tick(self.now + 1)
        self.assertEqual(self.mapping.reason, "手机建图心跳中断")
        self.assertEqual(self.mapping.key, key)
        self.assertIsNone(self.drive.operator)

    def test_resume_after_rehandshake_requires_matching_odometry_origin(self):
        status = dict(driver_online=True, settled=True, boot_id=17, cal_revision=4,
                      wheel_odom=dict(x_mm=0, y_mm=0, yaw_rad=0, frame=1))
        self.mapping.stop("preview", "")
        self.mapping.save(self.mapping.key, "初始")
        self.drive.session = 7
        self.drive.dispatch(status)
        self.mapping.start("phone", time.monotonic())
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

    def test_duplicate_encoder_timestamp_does_not_refresh_older_feedback(self):
        status = dict(driver_online=True, boot_id=7, cal_revision=4, feedback_age_ms=30,
                      wheel_odom=dict(t_ms=4000, x_mm=1, y_mm=2, yaw_rad=0, frame=1))
        self.drive.session = 1
        self.drive.dispatch(status, 10.)
        self.drive.dispatch(status, 10.25)
        self.assertAlmostEqual(self.drive.odom_at, 9.97)
        status["wheel_odom"]["t_ms"] += 250
        self.drive.dispatch(status, 10.4)
        self.assertAlmostEqual(self.drive.odom_at, 10.37)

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
        self.assertEqual(recovered.reason, "控制连接中断")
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
        m.start("phone", self.now)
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
        self.assertEqual(m.key, key)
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
    async def test_late_scan_is_discarded_then_a_fresh_result_resumes_the_same_draft(self):
        drive, lidar = Chassis(lambda *_: None), Lidar()
        m = Mapping(drive, lidar, background_scans=True)
        self.addCleanup(m.writer.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            m.store = MapStore(directory)
            now = time.monotonic()
            drive.odom, drive.odom_at = (0, 0, 0), now
            drive.online = drive.settled = True
            ranges = room_scan(0, 0, 0)
            lidar.publish(front=ranges[0], right=ranges[45], rear=ranges[90], left=ranges[135], ranges_mm=ranges)
            m.start("phone", now)
            drive.operator_ready = True
            key, original = m.key, m.grid
            drive.press("phone", "forward", DEFAULTS)
            stale = Grid((400, 0, 0))
            m.pending_scan = asyncio.get_running_loop().create_future()
            m.pending_scan.set_result(stale)
            m.scan_started = lidar.sample_at = now - .55
            m.tick(now)
            self.assertIs(m.grid, original)
            self.assertIsNone(drive.hold)
            self.assertIsNone(m.pending_scan)
            self.assertTrue(m.reason)
            lidar.sample_at = drive.odom_at = now + .1
            m.tick(now + .1)
            await m.pending_scan
            m.tick(now + .2)
            self.assertEqual((m.key, m.phase, m.reason), (key, "running", ""))
            self.assertIsNone(drive.hold)
            self.assertGreater(m.grid.revision, 0)
            m.flush()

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
