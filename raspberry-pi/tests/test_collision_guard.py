# SPDX-License-Identifier: Apache-2.0
import asyncio
import importlib
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import preferences
from chassis import Chassis
from lidar import Lidar


class GuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"HOME": directory, "ROVER_MAPS": directory + "/maps"}))
        self.enterContext(patch.object(preferences, "PREFERENCES", Path(directory) / "chassis.json"))
        self.enterContext(patch.object(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC, create=True))
        camera = types.ModuleType("camera")
        camera.Camera = Mock
        self.enterContext(patch.dict(sys.modules, {"camera": camera}))
        self.server = importlib.import_module("server")
        self.drive = Chassis(Mock())
        self.lidar = Lidar()
        self.peer = {"notice": "", "pilot": True}
        self.enterContext(patch.multiple(self.server, drive=self.drive, lidar=self.lidar, record=Mock(),
                                         clients={"phone": self.peer}, keys={}, settings=preferences.load_settings()))
        self.drive.online = self.drive.settled = True
        self.drive.reserve("phone")
        self.drive.operator_ready = True

    async def command(self, op, **fields):
        await self.server.message("phone", dict(op=op, ticket=time.monotonic(), **fields), {})

    def scan(self, front=1800, rear=1800, left=1800, right=1800, **fields):
        self.lidar.publish(front=front, rear=rear, left=left, right=right, **fields)

    async def test_direction_speed_and_missing_scans(self):
        with self.assertRaisesRegex(ValueError, "雷达扫描"):
            await self.command("down", direction="forward")
        self.scan(front=500, right=None)
        await self.command("down", direction="forward", gear="gear1")
        await self.command("up", direction="forward")
        with self.assertRaisesRegex(ValueError, "前方有障碍物"):
            await self.command("down", direction="forward", gear="gear4")
        await self.command("down", direction="reverse", gear="gear4")
        await self.command("up", direction="reverse")
        for direction in ("left", "right"):
            with self.assertRaisesRegex(ValueError, "缺少雷达测距"):
                await self.command("down", direction=direction)
        self.scan(rear=400)
        with self.assertRaisesRegex(ValueError, "后方有障碍物"):
            await self.command("down", direction="reverse", gear="gear1")
        with self.assertRaisesRegex(ValueError, "转向范围有障碍物"):
            await self.command("down", direction="left", gear="gear1")

    async def test_stop_during_hold_and_require_new_press(self):
        worker = asyncio.create_task(self.server.update_motion())
        async def stop_worker():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.addAsyncCleanup(stop_worker)
        for lost_scan in (False, True):
            self.scan()
            await self.command("down", direction="forward", gear="gear2")
            self.assertEqual(self.drive.hold, ("phone", "forward"))
            if lost_scan:
                self.scan(scan_started_at=time.monotonic() - .4)
            else:
                self.scan(front=490)
            self.drive.wake.clear()
            await asyncio.wait_for(self.drive.wake.wait(), .3)
            self.assertIsNone(self.drive.hold)
            self.assertIn("防碰撞", self.peer["notice"])
            self.scan()
            await self.command("hold", direction="forward")
            self.assertIsNone(self.drive.hold)

    async def test_rover_persists_switch_and_rechecks_on_enable(self):
        self.assertIs(self.server.settings["collision_guard"], True)
        await self.command("chassis_setting", key="collision_guard", value=False)
        self.assertIs(preferences.load_settings()["collision_guard"], False)
        await self.command("down", direction="reverse")
        self.server.guard_pilot_motion(time.monotonic())
        self.assertEqual(self.drive.hold, ("phone", "reverse"))
        await self.command("chassis_setting", key="collision_guard", value=True)
        self.assertIsNone(self.drive.hold)
        self.assertIs(preferences.load_settings()["collision_guard"], True)
        with self.assertRaises(ValueError):
            await self.command("chassis_setting", key="collision_guard", value=0)
