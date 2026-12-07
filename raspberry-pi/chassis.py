# SPDX-License-Identifier: Apache-2.0
"""USB link for the ESP32 line-delimited protocol. Only browser holds renew motion."""
import asyncio
import contextlib
import json
import logging
import math
import os
import re
import time
import uuid

import serial
from serial.tools import list_ports

logger = logging.getLogger(__name__)
# Log only reset evidence. Other serial messages can contain Wi-Fi credentials.
RESET_TEXT = re.compile(
    rb"rst:0x[0-9a-f]+(?:\s*\([a-z0-9_ -]{1,48}\))?"
    rb"|brownout detector was triggered|Task watchdog got triggered|Interrupt wdt timeout on CPU[0-9]+"
    rb"|Guru Meditation Error: Core\s+[0-9]+ panic'ed\s*\([a-z0-9 _:-]{1,80}\)"
    rb"|Backtrace:(?:\s+0x[0-9a-f]+:0x[0-9a-f]+){1,24}",
    re.IGNORECASE,
)

DIRECTIONS = {"forward": (1, 1), "reverse": (-1, -1), "left": (-1, 1), "right": (1, -1)}


# Match the ESP32 console's measured counts per revolution and tire diameter.
MM_PER_TICK = math.pi * 67.5 * (1 / 1784 + 1 / 1782) / 2
TURN_MM_S = {"slow": 60, "normal": 100, "fast": 160}
DEFAULTS = {"speed_mm_s": 200, "turn": "normal", "acceleration": "smooth"}


class SessionLost(Exception):
    """The USB device is still open but the ESP32 protocol session must be renewed."""


class Chassis:
    def __init__(self, notify):
        self.notify = notify
        self.port = None
        self.port_failed = False
        self.session = self.lease = self.window = self.seq = 0
        self.online = False
        self.boot_id = None
        self.odom = self.odom_frame = None
        self.odom_at = 0
        self.odom_sample = None
        self.last_stop_reason = None
        self.operator_fault = None
        self.min_ticks, self.max_ticks = 150, 9000
        self.calibrated = False
        self.manual_max = 0
        self.track_mm = 0
        self.precision_ops = set()
        self.angle_ready = False
        self.distance_action_ready = False
        self.command = None
        self.pending = {}
        self.manual_pending = {}
        self.last_manual = None
        self.manual_failure = None
        self.window_received_at = 0
        self.buffer = bytearray()
        self.hold = None
        self.operator = None
        self.operator_ready = False
        self.operator_deadline = 0
        self.deadline = 0
        self.battery_percent = None
        self.imu = None
        self.imu_at = 0
        self.last_state = 0
        self.settled = False
        self.wake = asyncio.Event()

    @property
    def speed_limit(self):
        if self.calibrated and self.manual_max > 0:
            return self.manual_max
        return int(self.max_ticks * MM_PER_TICK)

    def motion_command(self, direction, settings):
        left, right = DIRECTIONS[direction]
        speed = (settings.get("turn_mm_s", TURN_MM_S[settings["turn"]]) if left != right else settings["speed_mm_s"])
        speed = min(speed, self.speed_limit)
        acceleration = settings["acceleration"]
        if self.calibrated:
            return dict(op="drive", left_mm_s=round(left * speed), right_mm_s=round(right * speed),
                        acceleration=acceleration)
        ticks = max(self.min_ticks, min(self.max_ticks, round(speed / MM_PER_TICK)))
        return dict(op="drive_low", left_dir=left, right_dir=right, ticks_s=ticks,
                    acceleration=acceleration)

    def reserve(self, client):
        if not self.online or not self.settled or self.operator or self.hold or self.lease:
            return "底盘未就绪或已被占用"
        self.operator = client
        self.operator_fault = None
        self.operator_ready = False
        self.renew(client)
        self.wake.set()
        return ""

    def renew(self, client):
        if client == self.operator:
            self.operator_deadline = time.monotonic() + .75

    def leave(self, client):
        if client == self.operator:
            self.release(client)
            self.operator = None
            self.operator_ready = False
            self.wake.set()

    def press(self, client, direction, settings):
        if self.hold or (self.operator and (client != self.operator or not self.operator_ready)):
            return "busy"
        if not self.online:
            return "offline"
        self.command = self.motion_command(direction, settings)
        self.hold = (client, direction)
        self.deadline = time.monotonic() + .28
        self.wake.set()
        return "requested"

    def start_precision(self, client, direction, amount):
        turn = direction in ("left", "right")
        op = "turn_angle" if turn else "move_distance"
        if direction not in DIRECTIONS or type(amount) not in (int, float) or not (
                (1 if turn else .001) <= amount <= (360 if turn else 3)):
            return "Invalid target"
        if self.hold or (self.operator and (client != self.operator or not self.operator_ready)):
            return "busy"
        if not self.online:
            return "offline"
        if op not in self.precision_ops:
            return "Unsupported firmware"
        if not (self.angle_ready if turn else self.distance_action_ready):
            return "Calibration needed"
        target = amount if turn else amount * 1000
        if direction in ("reverse", "right"):
            target = -target
        self.command = {"op": op, "request_key": uuid.uuid4().hex,
                        ("angle_deg" if turn else "distance_mm"): target}
        self.hold = (client, "precision")
        self.deadline = time.monotonic() + .28
        self.wake.set()
        return "requested"

    async def precision_step(self, target):
        if getattr(self, "acknowledged", None) is not target:
            return await self.call(**self.command)
        key = self.command["request_key"]
        reply = await self.call("heartbeat")
        if reply.get("error") == "STALE_WINDOW":
            return reply
        status = await self.call("status", request_key=key)
        if self.hold is target and status.get("ok") and status.get("action_state") != "running":
            result = status.get("action_state")
            self.notify(target, "Completed" if result == "completed" else
                        "Stopped · " + str(status.get("action_reason", result)))
            self.hold = None
            return {"ok": True}
        return reply if status.get("ok") else status

    def keep(self, client, direction):
        if self.hold == (client, direction) and time.monotonic() < self.deadline:
            self.deadline = time.monotonic() + .28

    def release(self, client):
        if self.hold and self.hold[0] == client:
            self.hold = None
            self.wake.set()

    def read(self):
        try:
            self.receive(self.port.read(self.port.in_waiting or 1))
        except (OSError, serial.SerialException):
            asyncio.get_running_loop().remove_reader(self.port.fileno())
            self.port_failed = True
            self.online = False
            for f in self.pending.values():
                if not f.done():
                    f.set_exception(ConnectionError("USB disconnected"))
            self.wake.set()

    def receive(self, data):
        received_at = time.monotonic()
        self.buffer.extend(data)
        while b"\n" in self.buffer:
            raw, _, self.buffer = self.buffer.partition(b"\n")
            try:
                msg = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                marker = RESET_TEXT.search(raw)
                if marker:
                    logger.warning("ESP32 serial: %s", marker[0].decode("ascii"))
                continue
            if isinstance(msg, dict):
                # The encoder timestamp predates transmission of the JSON frame
                # over the 115200-baud 8N1 UART, including any following bytes.
                wire_seconds = (len(raw) + 1 + len(self.buffer)) * 10 / 115200
                self.dispatch(msg, received_at - wire_seconds)
        if len(self.buffer) > 16384:
            self.buffer.clear()

    def dispatch(self, msg, frame_started_at=None):
        boot_id = msg.get("boot_id")
        if type(boot_id) is int and boot_id != self.boot_id:
            logger.warning("ESP32 boot_id=%s previous=%s", boot_id, self.boot_id)
            self.boot_id = boot_id
            self.odom = None
            self.imu = None
            self.imu_at = 0
            self.last_stop_reason = None
        reason = msg.get("reason")
        if reason == "wheel_stalled" and self.operator_ready and self.lease:
            self.operator_fault = "车轮堵转，已停车。请检查轮胎是否受阻后继续建图"
        if isinstance(reason, str) and reason != self.last_stop_reason:
            self.last_stop_reason = reason
            if reason in ("timeout", "deadline", "feedback_lost", "disconnect", "imu_lost", "wheel_stalled"):
                logger.warning("ESP32 stop=%s boot_id=%s", reason, self.boot_id)
        if msg.get("event") == "control_window" and msg["lease"] == self.lease:
            self.window = msg["window"]
            self.window_received_at = time.monotonic()
            self.wake.set()
        if msg.get("id") in self.manual_pending:
            self.manual_reply(msg)
        if self.session and "driver_online" in msg:
            if "manual_max_mm_s" in msg:
                self.manual_max = int(msg["manual_max_mm_s"])
                self.calibrated = bool(msg.get("distance_ready")) and self.manual_max > 0
            calibration = msg.get("calibration")
            if isinstance(calibration, dict):
                track = calibration.get("track_mm")
                self.track_mm = track if type(track) in (float, int) and 20 < track < 1500 else 0
            self.angle_ready = bool(msg.get("precision_ready", msg.get("calibrated")))
            self.distance_action_ready = bool(msg.get("precision_ready", self.calibrated))
            self.settled = bool(msg.get("settled"))
            self.online = bool(msg["driver_online"])
            percent = msg.get("battery_percent")
            self.battery_percent = (percent if msg.get("battery_valid") is True and
                                    type(percent) is int and 0 <= percent <= 100 else None)
            self.last_state = time.monotonic()
            sample = msg.get("imu")
            if (isinstance(sample, dict) and type(sample.get("t_ms")) is int
                    and all(isinstance(sample.get(axis), list) and len(sample[axis]) == 3
                            and all(type(v) in (int, float) and math.isfinite(v) for v in sample[axis])
                            for axis in ("accel_g", "gyro_dps"))):
                if self.imu is None or self.imu["t_ms"] != sample["t_ms"]:
                    self.imu_at = self.last_state
                self.imu = {**sample, "status": "ready" if msg.get("yaw_ready") else "calibrating"}
            else:
                self.imu = None
            if not self.lease and (self.operator or self.hold):
                self.wake.set()
            odom = msg.get("wheel_odom") or {}
            values = tuple(odom.get(k) for k in ("x_mm", "y_mm", "yaw_rad"))
            if all(type(v) in (float, int) and math.isfinite(v) for v in values):
                self.odom = values
                frame = odom.get("frame")
                revision = msg.get("cal_revision")
                if type(frame) is int and type(boot_id) is int and type(revision) is int:
                    self.odom_frame = ("odom", boot_id, revision, frame)
                else:
                    # Older controllers cannot prove the origin survived a new handshake.
                    self.odom_frame = ("session", self.session, self.boot_id, revision)
                stamp = odom.get("t_ms")
                sample = self.odom_frame, stamp
                if type(stamp) is not int or sample != self.odom_sample:
                    origin = self.last_state if frame_started_at is None else frame_started_at
                    self.odom_at = origin - max(0, msg.get("feedback_age_ms", 0)) / 1000
                    self.odom_sample = sample
            else:
                self.odom = None
        future = self.pending.get(msg.get("id"))
        if future and not future.done():
            future.set_result(msg)

    def imu_snapshot(self, now):
        if not self.session or self.port_failed:
            return {"status": "unknown"}
        if now - self.last_state > 2:
            return {"status": "stale"}
        if self.imu is None:
            return {"status": "unavailable"}
        if now - self.imu_at > 1:
            return {"status": "stale"}
        return self.imu

    def send_request(self, op, **fields):
        if self.port_failed:
            raise ConnectionError("USB disconnected")
        self.seq += 1
        packet = dict(v=1, id=self.seq, session=self.session, op=op, **fields)
        if self.lease:
            packet.update(lease=self.lease, window=self.window)
        self.port.write(json.dumps(packet).encode() + b"\n")
        return self.seq

    async def call(self, op, **fields):
        seq = self.send_request(op, **fields)
        future = asyncio.get_running_loop().create_future()
        self.pending[seq] = future
        try:
            reply = await asyncio.wait_for(future, .45)
        except asyncio.TimeoutError as exc:
            raise SessionLost(f"{op} reply timed out") from exc
        finally:
            self.pending.pop(seq, None)
        if reply.get("error") == "SESSION":
            raise SessionLost(f"{op} rejected: SESSION")
        return reply

    def reset_manual(self):
        self.manual_pending.clear()
        self.last_manual = self.manual_failure = None

    def send_manual(self, target):
        if time.monotonic() - self.window_received_at >= .45:
            raise SessionLost("manual control window timed out")
        if self.manual_pending:
            oldest = next(iter(self.manual_pending.values()))
            if time.monotonic() - oldest[2] >= .45:
                raise SessionLost("manual drive reply timed out")
        if self.last_manual == (self.window, target) or (target and len(self.manual_pending) >= 5):
            return
        command = self.command if target else dict(op="drive_low", left_dir=0, right_dir=0)
        seq = self.send_request(**command)
        self.manual_pending[seq] = (self.window, target, time.monotonic())
        self.last_manual = (self.window, target)

    def manual_reply(self, msg):
        seq = msg["id"]
        window, target, _ = self.manual_pending[seq]
        # UART replies are ordered. A later reply also retires an earlier missing ack.
        for previous in list(self.manual_pending):
            if previous <= seq:
                del self.manual_pending[previous]
        error = msg.get("error")
        if msg.get("ok"):
            if target and self.hold is target and getattr(self, "acknowledged", None) is not target:
                self.notify(target, "drive_ack")
                self.acknowledged = target
        elif error == "STALE_WINDOW":
            if self.window == window and msg.get("lease") == self.lease and msg.get("window"):
                self.window = msg["window"]
        else:
            self.manual_failure = error or "Drive refused"
        self.wake.set()

    async def connected(self):
        hello = await self.call("hello")
        self.session = hello["session"]
        if "drive_low" not in hello.get("capabilities", []):
            raise ValueError("Unsupported controller")
        self.precision_ops = set(hello.get("capabilities", []))
        # Streaming lets the controller prioritize window events and omit a telemetry
        # frame under TX pressure. A solicited full status reply cannot be omitted.
        streaming = False
        if {"encoders", "wheel_odom"} <= self.precision_ops:
            streaming = (await self.call("subscribe", topic="encoders", hz=4)).get("ok")
        stream_supported = streaming
        self.min_ticks = int(hello.get("basic_ticks_min", 150))
        self.max_ticks = int(hello.get("basic_ticks_max", 9000))
        self.last_state = time.monotonic()
        lease_holder = lease_mode = None
        last_status_request = 0
        while True:
            self.wake.clear()
            if self.port_failed:
                raise ConnectionError("USB disconnected")
            if self.manual_failure:
                raise SessionLost(f"manual drive rejected: {self.manual_failure}")
            if self.hold and time.monotonic() >= self.deadline:
                self.notify(self.hold, "hold_timeout")
                self.hold = None
            if self.operator and (not self.online or time.monotonic() >= self.operator_deadline):
                self.leave(self.operator)
            target = self.hold
            operator = self.operator
            holder = operator or target
            mode = "precision" if target and target[1] == "precision" else "manual_pad"
            if self.lease and (holder is not lease_holder or mode != lease_mode):
                self.reset_manual()
                released = await self.call("release")
                if not released.get("ok"):
                    self.manual_failure = released.get("error", "release rejected")
                    raise SessionLost(f"release rejected: {self.manual_failure}")
                self.lease = self.window = 0
                lease_holder = lease_mode = None
                continue  # Recheck the input and its deadline after awaiting the device.
            if not self.lease and stream_supported and streaming != (mode != "precision"):
                # Precision actions already request their own full, keyed status.
                streaming = mode != "precision"
                reply = await self.call("subscribe", topic="encoders", hz=4 if streaming else 0)
                if not reply.get("ok"):
                    raise SessionLost("encoder subscription rejected")
                continue
            if holder and not self.lease:
                # Wait until the full streamed frame has drained from the narrow
                # UART before asking for a lease and its first control window.
                if streaming and time.monotonic() - self.last_state > .06:
                    if time.monotonic() - self.last_state > .45:
                        raise SessionLost("no fresh telemetry before claim")
                    try:
                        await asyncio.wait_for(self.wake.wait(), .05)
                    except asyncio.TimeoutError:
                        pass
                    continue
                reply = await self.call("claim", **{mode: True})
                if reply.get("ok"):
                    self.lease, self.window = reply["lease"], reply["window"]
                    self.window_received_at = time.monotonic()
                    lease_holder, lease_mode = holder, mode
                    self.operator_ready = operator is not None and self.operator == operator
                elif operator and self.operator_ready and reply.get("error") in ("BUSY", "NOT_READY") and reply.get("owner") == "free":
                    # Switching modes may need to wait for the previous action to settle.
                    await asyncio.sleep(.05)
                else:
                    self.notify(target or (operator, "session"), reply.get("error", "底盘拒绝驾驶"))
                    if operator:
                        self.leave(operator)
                    elif self.hold is target:
                        self.hold = None
                continue
            if self.lease and lease_mode == "manual_pad":
                self.send_manual(target)
            elif self.lease and target:
                reply = await self.precision_step(target)
                if reply.get("error") == "STALE_WINDOW" and reply.get("lease") == self.lease:
                    self.window = reply["window"]
                    continue
                if reply.get("ok") and self.hold is target and getattr(self, "acknowledged", None) is not target:
                    self.notify(target, "drive_ack")
                    self.acknowledged = target
                if not reply.get("ok"):
                    self.notify(target, reply.get("error", "Drive refused"))
                    if self.hold is target:
                        self.hold = None
                    continue
            # Pace full odometry replies on the 115200-baud link. Never block
            # a new drive window or neutral command waiting for telemetry.
            if "wheel_odom" in self.precision_ops and lease_mode != "precision":
                now = time.monotonic()
                if not streaming and now - self.last_state > .08 and now - last_status_request > .22:
                    self.send_request("status")
                    last_status_request = now
                if now - self.last_state > 1.5:
                    raise SessionLost("status telemetry timed out")
            elif not self.lease and time.monotonic() - self.last_state > .65:
                reply = await self.call("status")
                if not reply.get("ok"):
                    raise SessionLost("status rejected")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), .075)

    def clear_session(self):
        lost = self.manual_failure
        self.reset_manual()
        if self.hold or self.operator:
            message = "驾驶权已失效，请松开后重新操作" if lost == "NOT_OWNER" else "底盘连接中断，请松开后重新操作"
            self.notify(self.hold or (self.operator, "session"), message)
        self.hold = self.command = self.operator = self.acknowledged = None
        self.operator_ready = self.online = self.calibrated = self.settled = False
        self.battery_percent = None
        self.imu = None
        self.imu_at = 0
        self.track_mm = 0
        self.buffer.clear()
        self.odom = None
        self.session = self.lease = self.window = 0

    async def run(self):
        while True:
            try:
                path = os.environ.get("ROVER_SERIAL") or next(
                    (p.device for p in list_ports.comports() if (p.vid, p.pid) == (0x10c4, 0xea60)), None)
                if path:
                    port = serial.Serial(port=None, baudrate=115200, timeout=0, write_timeout=.05, exclusive=True)
                    port.port = path
                    port.dtr = port.rts = False
                    port.open()
                    self.port = port
                    self.port_failed = False
                    asyncio.get_running_loop().add_reader(port.fileno(), self.read)
                    while True:
                        try:
                            await self.connected()
                        except (SessionLost, ValueError, KeyError) as exc:
                            # Reopening the CP2102N can pulse EN. A fresh hello on
                            # the same port stops the old session without a board reset.
                            self.clear_session()
                            logger.warning("ESP32 re-handshake on open USB port: %s", exc)
                            await asyncio.sleep(.1)
            except (OSError, serial.SerialException) as exc:
                logger.warning("ESP32 USB I/O error: %s", exc)
            finally:
                if self.port:
                    asyncio.get_running_loop().remove_reader(self.port.fileno())
                    self.port.close()
                self.port = None
                self.clear_session()
            await asyncio.sleep(1)
