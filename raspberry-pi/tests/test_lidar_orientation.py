# SPDX-License-Identifier: Apache-2.0
import math
import unittest
from unittest.mock import patch

from lidar import CAMERA_MAST_BINS, ScanDecoder


class OrientationTests(unittest.TestCase):
    def test_camera_mast_uses_vehicle_bearings_and_preserves_nearer_obstacles(self):
        def scan(readings):
            packets = []
            for angle, mm in readings:
                correction = math.degrees(math.atan(21.8 * (1/mm - 1/155.3)))
                raw = (angle - 180 - correction) % 360
                packets.append((not packets, raw, raw, [mm * 4]))
            with patch("lidar.packets", return_value=packets + [packets[0]]):
                (result,) = ScanDecoder(180, CAMERA_MAST_BINS).feed(b"")
            return result

        sectors, ranges = scan([(167.1, 175), (172, 900), (174.9, 180)])
        self.assertIsNone(sectors["rear"])
        self.assertFalse(any(ranges))
        sectors, ranges = scan([(166.9, 305), (170, 175), (170, 140), (175.1, 290)])
        self.assertEqual(ranges[83:89], [305, 0, 140, 0, 0, 290])
        self.assertEqual(sectors["rear"], 140)

    def test_rear_facing_sensor_rotates_scan_bins_and_sectors_together(self):
        # Four distinct quarter-turn returns, followed by the next scan marker.
        packets = [(angle == 0, angle, angle, [distance * 4])
                   for angle, distance in [(0, 155), (90, 156), (180, 157), (270, 158), (0, 155)]]
        with patch("lidar.packets", return_value=packets):
            for yaw, expected in [(0, [155, 156, 157, 158]), (180, [157, 158, 155, 156])]:
                with self.subTest(yaw=yaw):
                    (sectors, ranges), = ScanDecoder(yaw).feed(b"")
                    self.assertEqual(ranges[::45], expected)
                    self.assertEqual([sectors[k] for k in ("front", "right", "rear", "left")], expected)
