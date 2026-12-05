# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import os
import unittest
from unittest.mock import patch

from chassis import Chassis, DEFAULTS


class MockPort:
    def __init__(self):
        self.rx, self.tx = os.pipe()
        self.requests = asyncio.Queue()
        self.in_waiting = 4096
        self.closed = False

    def open(self):
        pass

    def fileno(self):
        return self.rx

    def read(self, size):
        data = os.read(self.rx, size)
        if not data:
            raise OSError("unplugged")
        return data

    def write(self, data):
        self.requests.put_nowait(json.loads(data))

    def close(self):
        os.close(self.rx)
        if self.tx is not None:
            os.close(self.tx)
        self.closed = True

    async def expect(self, op):
        req = await asyncio.wait_for(self.requests.get(), 4)
        if req["op"] != op:
            raise AssertionError(req["op"])
        return req

    def reply(self, req, **values):
        os.write(self.tx, json.dumps(dict(id=req["id"], **values)).encode() + b"\n")


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def start_pilot(self):
        port = MockPort()
        notices = []
        drive = Chassis(lambda target, message: notices.append((target, message)))
        self.enterContext(patch.dict(os.environ, ROVER_SERIAL="mock"))
        self.enterContext(patch("chassis.serial.Serial", return_value=port))
        task = asyncio.create_task(drive.run())

        async def shutdown():
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.addAsyncCleanup(shutdown)
        hello = await port.expect("hello")
        port.reply(hello, ok=True, session=2, capabilities=["drive_low", "turn_angle"])
        status = await port.expect("status")
        port.reply(status, ok=True, driver_online=True, settled=True, precision_ready=True)
        await asyncio.sleep(.01)
        self.assertEqual(drive.reserve("app"), "")
        claim = await port.expect("claim")
        self.assertTrue(claim["manual_pad"])
        port.reply(claim, ok=True, lease=7, window=10)
        neutral = await port.expect("drive_low")
        self.assertEqual((neutral["left_dir"], neutral["right_dir"]), (0, 0))
        return port, drive, notices

    async def test_new_windows_and_release_do_not_wait_for_manual_ack(self):
        port, drive, notices = await self.start_pilot()
        self.assertEqual(drive.press("app", "forward", DEFAULTS), "requested")
        first = await port.expect("drive_low")
        self.assertEqual((first["left_dir"], first["window"]), (1, 10))
        os.write(port.tx, b'{"event":"control_window","lease":7,"window":11}\n')
        second = await port.expect("drive_low")
        self.assertEqual((second["left_dir"], second["window"]), (1, 11))
        port.reply(first, ok=False, error="STALE_WINDOW", lease=7, window=9)
        drive.release("app")
        zero = await port.expect("drive_low")
        self.assertEqual((zero["left_dir"], zero["right_dir"], zero["window"]), (0, 0, 11))
        port.reply(second, ok=True)
        port.reply(zero, ok=False, error="NOT_OWNER")
        await port.expect("hello")
        self.assertFalse(drive.operator_ready)
        self.assertIsNone(drive.hold)
        self.assertIsNone(drive.operator)
        self.assertNotIn((("app", "forward"), "drive_ack"), notices)

    async def test_precision_uses_separate_lease_and_returns_to_neutral(self):
        port, drive, _ = await self.start_pilot()
        self.assertEqual(drive.start_precision("app", "left", 10), "requested")
        release = await port.expect("release")
        self.assertEqual(release["lease"], 7)
        port.reply(release, ok=True)
        claim = await port.expect("claim")
        self.assertTrue(claim["precision"])
        port.reply(claim, ok=True, lease=8, window=12)
        turn = await port.expect("turn_angle")
        self.assertEqual(turn["lease"], 8)
        drive.release("app")
        port.reply(turn, ok=True)
        release = await port.expect("release")
        self.assertEqual(release["lease"], 8)
        port.reply(release, ok=True)
        claim = await port.expect("claim")
        self.assertTrue(claim["manual_pad"])
        port.reply(claim, ok=True, lease=9, window=13)
        neutral = await port.expect("drive_low")
        self.assertEqual((neutral["left_dir"], neutral["right_dir"], neutral["lease"]), (0, 0, 9))

    async def test_mode_switch_after_lease_loss_discards_waiting_action(self):
        port, drive, _ = await self.start_pilot()
        self.assertEqual(drive.start_precision("app", "left", 10), "requested")
        release = await port.expect("release")
        port.reply(release, ok=False, error="NOT_OWNER")
        await port.expect("hello")
        self.assertIsNone(drive.hold)
        self.assertIsNone(drive.operator)

    async def test_lost_claim_reply_never_replays_motion_or_reopens_usb(self):
        port = MockPort()
        drive = Chassis(lambda *args: None)
        with patch.dict(os.environ, ROVER_SERIAL="mock"), patch("chassis.serial.Serial", return_value=port) as serial:
            task = asyncio.create_task(drive.run())
            try:
                hello = await port.expect("hello")
                port.reply(hello, ok=True, session=2, capabilities=["drive_low"])
                status = await port.expect("status")
                port.reply(status, ok=True, driver_online=True, settled=True)
                await asyncio.sleep(.01)
                self.assertEqual(drive.reserve("app"), "")
                lost = await port.expect("claim")
                hello = await port.expect("hello")
                self.assertEqual(hello["session"], 0)
                self.assertIsNone(drive.operator)
                self.assertFalse(drive.online)
                port.reply(lost, ok=True, lease=7, window=3)  # late reply from the old session
                port.reply(hello, ok=True, session=4, capabilities=["drive_low"])
                status = await port.expect("status")
                self.assertEqual(status["session"], 4)
                self.assertNotIn("lease", status)
                port.reply(status, ok=False, error="SESSION")
                await port.expect("hello")
                serial.assert_called_once()
                self.assertFalse(port.closed)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_odometry_polling_keeps_manual_control_windows_responsive(self):
        port = MockPort()
        drive = Chassis(lambda *args: None)
        with patch.dict(os.environ, ROVER_SERIAL="mock"), patch("chassis.serial.Serial", return_value=port):
            task = asyncio.create_task(drive.run())
            try:
                hello = await port.expect("hello")
                port.reply(hello, ok=True, session=2, capabilities=["drive_low", "wheel_odom", "encoders"])
                status = await port.expect("status")
                port.reply(status, ok=True, driver_online=True, settled=True,
                           wheel_odom={"x_mm": 0, "y_mm": 0, "yaw_rad": 0})
                await asyncio.sleep(.02)
                self.assertEqual(drive.odom, (0, 0, 0))
                self.assertEqual(drive.reserve("app"), "")
                claim = await port.expect("claim")
                port.reply(claim, ok=True, lease=7, window=10)
                port.reply(await port.expect("drive_low"), ok=True)
                next_status = await port.expect("status")
                os.write(port.tx, b'{"event":"control_window","lease":7,"window":11}\n')
                neutral = await port.expect("drive_low")
                self.assertEqual((neutral["window"], neutral["left_dir"], neutral["right_dir"]), (11, 0, 0))
                port.reply(next_status, ok=True, driver_online=True, settled=True,
                           wheel_odom={"x_mm": 20, "y_mm": 0, "yaw_rad": 0})
                port.reply(neutral, ok=True)
                await asyncio.sleep(.02)
                self.assertEqual(drive.odom, (20, 0, 0))
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_physical_disconnect_reopens_device(self):
        first, second = MockPort(), MockPort()
        drive = Chassis(lambda *args: None)
        with patch.dict(os.environ, ROVER_SERIAL="mock"), patch("chassis.serial.Serial", side_effect=[first, second]):
            task = asyncio.create_task(drive.run())
            try:
                await first.expect("hello")
                os.close(first.tx)
                first.tx = None
                await second.expect("hello")
                self.assertTrue(first.closed)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
