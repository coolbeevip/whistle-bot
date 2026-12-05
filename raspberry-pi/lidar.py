# SPDX-License-Identifier: Apache-2.0
"""Read X3 Pro scans and publish polar ranges and four sector distances."""
import asyncio
import logging
import math
import os
import struct
import time

import serial


def packets(buffer):
    """Consume complete checksummed X3 Pro packets, keeping a partial tail."""
    while len(buffer) >= 10:
        start = buffer.find(b"\xaa\x55")
        if start < 0:
            del buffer[:-1]
            return
        del buffer[:start]
        if len(buffer) < 10:
            return
        header, control, first, last, expected = struct.unpack_from("<5H", buffer)
        count = control >> 8
        if not count or not (first & last & 1) or max(first, last) >= 360 * 128:
            del buffer[0]
            continue
        length = 10 + count * 2
        if len(buffer) < length:
            return
        samples = struct.unpack_from(f"<{count}H", buffer, 10)
        checksum = header ^ control ^ first ^ last
        for value in samples:
            checksum ^= value
        if checksum != expected:
            del buffer[0]
            continue
        del buffer[:length]
        yield control & 1, (first >> 1) / 64, (last >> 1) / 64, samples


class ScanDecoder:
    """Accumulate sector minima between successive revolution markers."""

    def __init__(self, yaw_deg=0):
        # Clockwise bearing of the sensor's zero ray relative to the vehicle nose.
        self.yaw_deg = yaw_deg
        self.buffer = bytearray()
        self.sectors = None
        self.ranges = None
        self.started = 0.0

    def feed(self, data):
        self.buffer.extend(data)
        for new_turn, first, last, samples in packets(self.buffer):
            if new_turn:
                now = time.monotonic()
                if self.sectors is not None and now - self.started < 1:
                    yield self.sectors, self.ranges
                self.started = now
                self.sectors = dict.fromkeys(("front", "right", "rear", "left"))
                self.ranges = [0] * 180  # Clockwise 2-degree bins. Zero means no return.
            if self.sectors is None:
                continue
            step = ((last - first) % 360) / max(1, len(samples) - 1)
            for index, raw in enumerate(samples):
                mm = raw / 4
                if 100 <= mm <= 8000:
                    correction = math.degrees(math.atan(21.8 * (1 / mm - 1 / 155.3)))
                    angle = first + index * step + correction + self.yaw_deg
                    bin_index = int((angle + 1) % 360 // 2)
                    previous = self.ranges[bin_index]
                    if not previous or mm < previous:
                        self.ranges[bin_index] = round(mm)
                    sector = ("front", "right", "rear", "left")[int((angle + 45) % 360 // 90)]
                    if self.sectors[sector] is None or mm < self.sectors[sector]:
                        self.sectors[sector] = mm


class Lidar:
    def __init__(self):
        self.sectors = None
        self.ranges = None
        self.sample_at = 0.0

    async def run(self):
        path = os.environ.get("ROVER_LIDAR_SERIAL")
        if not path:
            return
        yaw_deg = float(os.environ.get("ROVER_LIDAR_YAW_DEG", "0"))
        if not math.isfinite(yaw_deg):
            raise ValueError("ROVER_LIDAR_YAW_DEG must be finite")
        while True:
            try:
                port = serial.Serial(None, 115200, timeout=0, exclusive=True)
                port.port = path
                port.dtr = port.rts = False
                port.open()
                with port:
                    decoder = ScanDecoder(yaw_deg)
                    while True:
                        for sectors, ranges in decoder.feed(port.read(4096)):
                            self.publish(**sectors, ranges_mm=ranges)
                        await asyncio.sleep(.025)
            except OSError as exc:
                logging.debug("Lidar serial unavailable: %s", exc)
                await asyncio.sleep(1)

    def publish(self, *, front, right, rear, left, ranges_mm=None):
        """Nearest distance in millimetres per sector; None means no valid return."""
        sample = dict(front=front, right=right, rear=rear, left=left)
        for distance in sample.values():
            if distance is not None and (type(distance) not in (int, float)
                                         or not math.isfinite(distance) or distance < 0):
                raise ValueError("Invalid lidar distance")
        self.sectors = sample
        self.ranges = ranges_mm
        self.sample_at = time.monotonic()

    def snapshot(self, now):
        if self.sectors is None:
            return {"status": "unavailable"}
        if now - self.sample_at > 1:
            return {"status": "stale"}
        snapshot = {"status": "live", "sectors_mm": self.sectors.copy()}
        if self.ranges is not None:
            snapshot["ranges_mm"] = self.ranges.copy()
        return snapshot
