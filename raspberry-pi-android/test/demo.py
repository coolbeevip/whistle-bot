# SPDX-License-Identifier: Apache-2.0
"""Loopback-only integration bench. No serial port or camera is opened."""
import argparse
import asyncio
import math
import os
import socket
from pathlib import Path
import sys
import tempfile
import time
from types import ModuleType

from aiohttp import web

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "raspberry-pi"))
sys.path.insert(0, str(HERE.parents[1] / "raspberry-pi" / "tests"))
from room_course import room_scan

JPEG = (HERE / "fixtures" / "camera.jpg").read_bytes()


class BenchCamera:
    def frame(self, after, width):
        number = int(args.frame_clock.read_text()) if args.frame_clock and args.frame_clock.exists() else time.monotonic_ns()
        return JPEG, number


async def pilot_page(request):
    return web.FileResponse(HERE.parent / "www" / "index.html")


async def simulation(app):
    service.drive.online = service.drive.settled = True
    x = y = heading = 0.0
    async def tick():
        nonlocal x, y, heading
        while True:
            drive = service.drive
            if drive.operator and time.monotonic() >= drive.operator_deadline:
                drive.leave(drive.operator)
            drive.operator_ready = bool(drive.operator)
            if drive.hold and time.monotonic() >= drive.deadline:
                drive.release(drive.hold[0])
            drive.settled = drive.hold is None
            if drive.hold:
                direction = drive.hold[1]
                if direction in ("forward", "reverse"):
                    distance = 5 if direction == "forward" else -5
                    x += distance * math.cos(heading)
                    y += distance * math.sin(heading)
                elif direction in ("left", "right"):
                    heading += .03 if direction == "left" else -.03
            drive.odom = x, y, heading
            drive.odom_frame = 1, 1, 1
            drive.odom_at = time.monotonic()
            if app["demo_lidar"]:
                ranges = room_scan(x, y, heading)
                sectors = [min((ranges[(center+i)%180] for i in range(-22,23)
                                if ranges[(center+i)%180]), default=None) for center in (0,45,90,135)]
                service.lidar.publish(front=sectors[0], right=sectors[1], rear=sectors[2],
                                      left=sectors[3], ranges_mm=ranges)
            await asyncio.sleep(.05)
    worker = asyncio.create_task(tick())
    mapper = asyncio.create_task(service.update_mapping())
    yield
    worker.cancel()
    mapper.cancel()
    await asyncio.gather(worker, mapper, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--lidar", action="store_true", help="publish synthetic sector distances")
    parser.add_argument("--frame-clock", type=Path, help="file containing a controlled sensor timestamp")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as home:
        os.environ["ROVER_MAPS"] = home + "/maps"
        os.environ["HOME"] = home
        camera_module = ModuleType("camera")
        camera_module.Camera = BenchCamera
        sys.modules["camera"] = camera_module
        if not hasattr(time, "CLOCK_BOOTTIME"):
            time.CLOCK_BOOTTIME = time.CLOCK_MONOTONIC
        import server as service
        app = web.Application()
        app["demo_lidar"] = args.lidar
        app["pilot_demo"] = True
        app.cleanup_ctx.append(simulation)
        app.add_routes([web.get("/frame.jpg", service.frame), web.get("/control", service.socket),
                        web.get("/", pilot_page), web.static("/", HERE.parent / "www")])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", args.port))
            web.run_app(app, sock=listener)
