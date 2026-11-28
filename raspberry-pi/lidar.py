# SPDX-License-Identifier: Apache-2.0
"""Latest Pi-mounted lidar sample. A future driver publishes on the service event loop."""
import math
import time


class Lidar:
    def __init__(self):
        self.sectors = None
        self.sample_at = 0.0

    def publish(self, *, front, right, rear, left):
        """Nearest distance in millimetres per sector; None means no valid return."""
        sample = dict(front=front, right=right, rear=rear, left=left)
        for distance in sample.values():
            if distance is not None and (type(distance) not in (int, float)
                                         or not math.isfinite(distance) or distance < 0):
                raise ValueError("Invalid lidar distance")
        self.sectors = sample
        self.sample_at = time.monotonic()

    def snapshot(self, now):
        if self.sectors is None:
            return {"status": "unavailable"}
        if now - self.sample_at > 1:
            return {"status": "stale"}
        return {"status": "live", "sectors_mm": self.sectors.copy()}
