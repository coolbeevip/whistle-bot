# SPDX-License-Identifier: Apache-2.0
"""Loopback-only integration bench. No serial port or camera is opened."""
import argparse
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock, patch

from aiohttp import web

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "raspberry-pi"))
JPEG = (HERE / "fixtures" / "camera.jpg").read_bytes()


async def pilot_page(request):
    return web.FileResponse(HERE.parent / "www" / "index.html")


async def simulation(app):
    service.drive.online = service.drive.settled = True
    async def tick():
        while True:
            drive = service.drive
            if drive.hold and time.monotonic() >= drive.deadline:
                drive.release(drive.hold[0])
            drive.settled = drive.hold is None
            if app["demo_lidar"]:
                service.lidar.publish(front=800, right=1200, rear=None, left=650)
            await asyncio.sleep(.05)
    worker = asyncio.create_task(tick())
    yield
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--lidar", action="store_true", help="publish synthetic sector distances")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home), patch.dict(
        sys.modules, {"camera": Mock()}
    ), patch.object(time, "CLOCK_BOOTTIME", getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC), create=True):
        import server as service
        service.camera.frame.side_effect = lambda *_: (JPEG, time.monotonic_ns())
        app = web.Application()
        app["demo_lidar"] = args.lidar
        app["pilot_demo"] = True
        app.cleanup_ctx.append(simulation)
        app.add_routes([web.get("/frame.jpg", service.frame), web.get("/control", service.socket),
                        web.get("/", pilot_page), web.static("/", HERE.parent / "www")])
        web.run_app(app, host="127.0.0.1", port=args.port)
