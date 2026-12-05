# SPDX-License-Identifier: Apache-2.0
import unittest
from unittest.mock import patch

from lidar import ScanDecoder


class OrientationTests(unittest.TestCase):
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
