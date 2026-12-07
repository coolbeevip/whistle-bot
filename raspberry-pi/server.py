# SPDX-License-Identifier: Apache-2.0
"""Local rover console, USB drive bridge, and paired camera/input recordings."""
import asyncio
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from aiohttp import web, WSMsgType
from auto_drive import AutoDrive, OWNER, ask, configuration, save_config
from recording import MIN_FREE, Recording, stamp
from camera import Camera
from lidar import Lidar
from mapping import Mapping
from map_navigation import Navigator, SavedMapPosition
from resolutions import SIZES
from chassis import Chassis, DIRECTIONS, TURN_MM_S
from preferences import GEARS, load_settings, update_setting

ROOT = Path(__file__).parent
VIDEOS = Path(os.environ.get("ROVER_RECORDINGS", Path.home() / "Videos/whistle-rover"))
ID = re.compile(r"\d{8}T\d{6}Z-[a-f0-9]{8}")


PILOT_ORIGIN = "http://whistle-pi.localhost"
camera = Camera()
lidar = Lidar()
record = Recording(camera, VIDEOS)
clients = {}
keys = {}


def drive_result(target, result):
    client, direction = target
    record.add("drive_result", client=client, direction=direction, result=result)
    if client == OWNER and result != "drive_ack":
        auto.outcome = result
    if client in clients and result != "drive_ack":
        clients[client]["notice"] = result


drive = Chassis(drive_result)
mapping = Mapping(drive, lidar, background_scans=True)
navigator = Navigator(drive, lidar, mapping.store)
auto = AutoDrive(drive, camera, record.add)


settings = load_settings()


def lift(client, when, reason):
    direction = keys.pop(client, None)
    if drive.hold == (client, "precision"):
        drive_result(drive.hold, "Stopped")
    drive.release(client)
    if direction:
        record.add("up", when, direction=direction, client=client, reason=reason)


def guard_pilot_motion(now):
    if not drive.hold or not settings["collision_guard"]:
        return
    client, direction = drive.hold
    if client != drive.operator or client in (mapping.owner, navigator.owner) or direction not in DIRECTIONS:
        return
    reason = lidar.drive_block_reason(direction, clients[client]["pilot_speed"], now)
    if reason:
        lift(client, stamp(), "collision_guard")
        clients[client]["notice"] = reason


async def message(client, data, when):
    op = data.get("op")
    direction = data.get("direction")
    now = time.monotonic()
    fresh = 0 <= now - float(data.get("ticket", 0)) <= .35
    peer = clients[client]
    if op == "map_view":
        if navigator.owner == client:
            navigator.stop("已离开导航地图，小车已停车")
        peer["map_view"] = bool(data.get("active"))
        position_key = data.get("position_id") if peer["map_view"] else None
        tracker = peer.get("position")
        if tracker and tracker.key != position_key:
            tracker.close()
            del peer["position"]
        if position_key and position_key == peer.get("opened_map") and "position" not in peer:
            peer["position"] = SavedMapPosition(mapping.store, position_key)
        if not peer["map_view"]:
            peer.pop("opened_map", None)
        if not peer["map_view"] and client == mapping.owner:
            lift(client, when, "exit_map")
            mapping.stop("paused", "已离开建图界面")
        peer.pop("map_revision", None)
        peer.pop("library_version", None)
        return
    if isinstance(op, str) and op.startswith("map_"):
        if op == "map_nav_stop":
            if navigator.owner == client:
                navigator.stop("已取消导航")
            return
        if op == "map_nav_keep":
            if fresh and peer.get("opened_map") == data.get("id") == navigator.map_id:
                navigator.keep(client, now)
            return
        if op == "map_navigate":
            key = data.get("id")
            if not fresh or not key or not peer.get("map_view") or peer.get("opened_map") != key:
                raise ValueError("请重新打开地图并选点")
            if mapping.owner or auto.task:
                raise ValueError("底盘正在执行其他任务")
            tracker = peer.get("position")
            hint = (tracker.pose if tracker and tracker.key == key and tracker.pose is not None
                    and lidar.ranges and tracker.consistent(lidar.ranges, lidar.mast_bins) else None)
            navigator.start(client,key,(data.get("x"),data.get("y")),now,hint)
            peer["notice"] = ""
            return
        if navigator.owner and (op in ("map_manual","map_resume","map_extend") or
                                op == "map_delete" and data.get("id") == navigator.map_id):
            raise ValueError("请先停止到点导航")
        if op == "map_open" and client == navigator.owner:
            navigator.stop("已切换地图，小车已停车")
        if op == "map_keep":
            if fresh:
                mapping.keep(client, now)
            return
        starts_motion = op in ("map_manual", "map_resume", "map_extend")
        if starts_motion and not 0 <= now - float(data.get("ticket", 0)) <= 1:
            raise ValueError("操作已过期，请重试")
        if starts_motion:
            if not peer.get("map_view") or (op == "map_resume" and data.get("id") != mapping.key):
                raise ValueError("请重新打开当前草稿")
            if op == "map_extend" and (not data.get("id") or peer.get("opened_map") != data["id"]):
                raise ValueError("请重新打开要续建的地图")
            if auto.task:
                raise ValueError("底盘被占用")
            mapping.start(client, now, resume=op == "map_resume",
                          source=data.get("id") if op == "map_extend" else None, at_home=data.get("at_home") is True)
        elif op in ("map_pause", "map_finish"):
            if (client == mapping.owner and (op == "map_pause" or data.get("id") == mapping.key)) or (
                    op == "map_finish" and mapping.phase == "paused" and data.get("id") == mapping.key):
                lift(client, when, "map_stop")
                mapping.stop("paused" if op == "map_pause" else "preview", "已切换到驾驶" if op == "map_pause" else "")
        elif op == "map_discard":
            mapping.discard(data.get("id"))
        elif op == "map_save":
            mapping.save(data.get("id"), data.get("name"))
        elif op == "map_rename":
            mapping.store.rename(data.get("id"), data.get("name"))
            mapping.library_version += 1
        elif op == "map_delete":
            mapping.store.delete(data.get("id"))
            mapping.library_version += 1
        elif op == "map_point":
            key = data.get("id")
            if not peer.get("map_view") or not key:
                raise ValueError("请先打开地图")
            if data.get("draft"):
                if key != mapping.key or (mapping.owner and mapping.owner != client):
                    raise ValueError("草稿已切换，请重新打开")
                grid = mapping.grid
                grid.add_point(data)
                try:
                    write = mapping.checkpoint()
                    if write:
                        await asyncio.wrap_future(write)
                except (OSError, sqlite3.Error):
                    raise ValueError("点位暂存在草稿中，请检查车端存储后保存")
            else:
                if peer.get("opened_map") != key:
                    raise ValueError("请重新打开要标注的地图")
                await asyncio.to_thread(mapping.store.mark, key, data)
                saved = await asyncio.to_thread(mapping.store.preview, key)
                for viewer in clients.values():
                    if viewer.get("opened_map") == key:
                        viewer["saved_map"] = saved
        elif op == "map_open":
            peer["opened_map"] = data.get("id")
            peer["saved_map"] = await asyncio.to_thread(mapping.store.preview, data.get("id"))
        else:
            raise ValueError("不支持此建图操作")
        peer["notice"] = ""
        return
    if navigator.owner and (op in ("down","hold","precision","auto_start","pilot_claim") or client == navigator.owner):
        return
    if mapping.owner == client:
        if op == "pilot_leave":
            mapping.stop("paused", "已退出驾驶")
        elif op not in ("down", "hold", "up"):
            return
    if op in ("down", "hold", "precision", "auto_start") and peer.get("map_view"):
        if mapping.owner != client or mapping.phase != "running" or op not in ("down", "hold"):
            raise ValueError("建图已暂停")
        if mapping.reason:
            peer["notice"] = ""
            return
    if op == "pilot_claim":
        clients[client]["notice"] = drive.reserve(client) if fresh and not auto.task else "无法取得驾驶权"
        return
    if op == "pilot_keep":
        if fresh:
            drive.renew(client)
        return
    if op == "pilot_leave":
        lift(client, when, "exit")
        drive.leave(client)
        return
    if op in ("auto_start", "down", "precision") and (
            drive.operator and drive.operator != client or
            clients[client].get("pilot") and not (drive.operator == client and drive.operator_ready)):
        raise ValueError("请先取得驾驶权")
    if op == "auto_start":
        if not fresh:
            raise ValueError("Input expired")
        auto.start(client, data.get("instruction"))
        clients[client]["notice"] = ""
        return
    if op == "auto_stop":
        auto.stop()
        return
    if auto.task and op in ("down", "precision"):
        raise ValueError("Stopping…" if auto.cancelled else "Auto in use")
    if op == "down" and direction in DIRECTIONS and client not in keys:
        press_settings = settings
        if "gear" in data:
            gear = data["gear"]
            if not isinstance(gear, str) or gear not in GEARS:
                raise ValueError("Invalid driving gear")
            press_settings = {**settings, "gear": gear, "speed_mm_s": GEARS[gear],
                              "turn_mm_s": GEARS[gear]}
        if drive.operator == client and mapping.owner != client:
            speed = (press_settings["speed_mm_s"] if direction in ("forward", "reverse")
                     else press_settings.get("turn_mm_s", TURN_MM_S[press_settings["turn"]]))
            peer["pilot_speed"] = speed
            if settings["collision_guard"]:
                reason = lidar.drive_block_reason(direction, speed, now)
                if reason:
                    raise ValueError(reason)
        keys[client] = direction
        result = drive.press(client, direction, press_settings) if fresh else "expired"
        clients[client]["notice"] = "" if result == "requested" else result
        record.add("down", when, direction=direction, client=client, dispatch=result, settings=press_settings.copy(),
                   command=drive.command if result == "requested" else None)
    elif op == "precision":
        result = drive.start_precision(client, direction, data.get("amount")) if fresh else "expired"
        clients[client]["notice"] = "" if result == "requested" else result
        record.add("precision", when, client=client, direction=direction, amount=data.get("amount"),
                   dispatch=result, command=drive.command if result == "requested" else None)
    elif op == "precision_keep" and fresh:
        drive.keep(client, "precision")
    elif op == "precision_stop" and drive.hold == (client, "precision"):
        lift(client, when, "stop")
    elif op == "chassis_setting":
        key, value = data.get("key"), data.get("value")
        if key == "collision_guard":
            if not fresh:
                raise ValueError("设置已过期，请重试")
            if value is False and (drive.hold or drive.operator not in (None, client)):
                raise ValueError("请在驾驶结束后关闭防碰撞")
        changed = update_setting(settings, key, value, drive.speed_limit)
        if changed is not None:
            record.add("chassis_setting", when, client=client, key=changed, value=value)
        if key == "collision_guard":
            peer["notice"] = ""
            guard_pilot_motion(now)
    elif op == "hold" and fresh:
        drive.keep(client, direction)
    elif op == "up" and keys.get(client) == direction:
        lift(client, when, data.get("reason", "release"))
    elif op in ("record", "finish"):
        task = asyncio.create_task(toggle_recording(client, op, when, dict(keys), data.get("record_width", 1280)))
        recording_tasks.add(task)
        task.add_done_callback(recording_tasks.discard)


recording_tasks = set()


async def toggle_recording(client, op, when, held, width):
    try:
        if op == "record":
            await record.start(when, held, width, settings, drive.command if drive.hold else None)
        else:
            await record.stop(when, "button", held)
    except Exception as exc:
        logging.exception("Recording command failed")
        if client in clients:
            clients[client]["notice"] = str(exc)[:120]


async def socket(request):
    if request.headers.get("Origin") not in ("http://" + request.host, PILOT_ORIGIN):
        raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=2048, heartbeat=5)
    await ws.prepare(request)
    client = uuid.uuid4().hex[:12]
    clients[client] = {"notice": "", "pilot": request.headers.get("Origin") == PILOT_ORIGIN}

    async def send_status():
        while True:
            now = time.monotonic()
            extra = {}
            peer = clients[client]
            if peer.get("map_view"):
                extra["navigation"] = navigator.snapshot(client)
                tracker = peer.get("position")
                if tracker and tracker.key == peer.get("opened_map"):
                    extra["map_position"] = tracker.update(
                        drive, lidar, now, bool(navigator.owner or mapping.owner or drive.operator
                                                or drive.hold or drive.lease or auto.task))
                extra["mapping"] = dict(phase=mapping.phase, mode="manual", id=mapping.key,
                                        owner=mapping.owner == client, reason=mapping.reason,
                                        supports_points=True, supports_home=True,
                                        has_home=bool(mapping.grid and mapping.grid.home),
                                        can_extend=True, can_discard=mapping.phase == "preview")
                if mapping.owner:
                    extra["mapping"]["odom_age_ms"] = (max(0, round((now-drive.odom_at)*1000))
                                                        if drive.odom is not None else None)
                revision = (mapping.key, mapping.grid.revision) if mapping.grid else None
                if revision and peer.get("map_revision") != revision:
                    extra["map_image"] = mapping.grid.snapshot()
                    peer["map_revision"] = revision
                if peer.get("library_version") != mapping.library_version:
                    try:
                        extra["maps"] = mapping.store.entries()
                        peer["library_version"] = mapping.library_version
                    except (OSError, sqlite3.Error):
                        peer["notice"] = "无法读取地图列表"
                if "saved_map" in peer:
                    extra["saved_map"] = peer.pop("saved_map")
            await ws.send_json({**extra, "ticket": now, "online": drive.online, "phase": record.phase,
                                "battery_percent": drive.battery_percent if drive.online and now - drive.last_state < 2 else None,
                                "imu": drive.imu_snapshot(now), "lidar": lidar.snapshot(now), "pilot_camera": True, "pilot_gears": True,
                                "demo": request.app.get("pilot_demo", False),
                                "precision_active": drive.hold == (client, "precision"),
                                "auto": {"active": bool(auto.task), "status": auto.status, "step": auto.step,
                                         "instruction": auto.instruction, "configured": bool(auto.config)},
                                "settled": drive.settled, "drive_busy": bool(drive.operator or drive.hold or drive.lease or auto.task),
                                "pilot_owner": drive.operator == client and drive.operator_ready,
                                "distance_ready": drive.distance_action_ready and "move_distance" in drive.precision_ops,
                                "angle_ready": drive.angle_ready and "turn_angle" in drive.precision_ops,
                                "settings": settings, "speed_limit_mm_s": drive.speed_limit,
                                "elapsed": int(now - record.started) if record.name else 0,
                                "notice": clients[client]["notice"]})
            await asyncio.sleep(.12)

    sender = asyncio.create_task(send_status())
    try:
        async for packet in ws:
            if packet.type != WSMsgType.TEXT:
                break
            try:
                data = json.loads(packet.data)
                browser = data.get("browser_ms")
                if not isinstance(browser, (float, int)) or not math.isfinite(browser):
                    raise ValueError("Missing timestamp")
                await message(client, data, stamp(browser))
            except Exception as exc:
                clients[client]["notice"] = str(exc)[:120]
    finally:
        if client == navigator.owner:
            navigator.stop("控制连接中断，已停车")
        if client == mapping.owner:
            mapping.stop("paused", "控制连接中断")
        if client == auto.owner:
            auto.stop()
        lift(client, stamp(), "disconnect")
        drive.leave(client)
        if clients[client].get("position"):
            clients[client]["position"].close()
        clients.pop(client, None)
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
    return ws


async def ai_settings(request):
    if request.method == "POST":
        if request.headers.get("Origin") != "http://" + request.host:
            raise web.HTTPForbidden()
        try:
            data = await request.json()
            config = configuration(data, auto.config)
            if request.path.endswith("/test"):
                action, _ = await ask(config, camera, "Connection test. Return stop.", 0)
                return web.json_response({"status": "Connected · " + action})
            if auto.task:
                raise ValueError("Stop Auto before changing settings")
            save_config(config)
            auto.config = config
        except (ValueError, AttributeError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        except Exception as exc:
            raise web.HTTPBadGateway(text="AI test failed or timed out") from exc
    return web.json_response({k: auto.config.get(k, "") for k in ("endpoint", "model")},
                             headers={"Cache-Control": "no-store"})


async def frame(request):
    try:
        after = int(request.query.get("after", -1))
        width = int(request.query.get("width", 640))
        if width not in SIZES:
            raise ValueError("Unsupported preview resolution")
        jpeg, number = await asyncio.to_thread(camera.frame, after, width)
        headers = {"X-Frame": str(number), "Cache-Control": "no-store", "Vary": "Origin"}
        if request.headers.get("Origin") == PILOT_ORIGIN:
            headers["Access-Control-Allow-Origin"] = PILOT_ORIGIN
            headers["Access-Control-Expose-Headers"] = "X-Frame"
        return web.Response(body=jpeg, content_type="image/jpeg", headers=headers)
    except ValueError:
        raise web.HTTPBadRequest()
    except Exception as exc:
        raise web.HTTPServiceUnavailable(text=str(exc))


async def downloads(request):
    name, ext = request.match_info["name"], request.match_info["ext"]
    if not ID.fullmatch(name) or ext not in ("mp4", "json"):
        raise web.HTTPNotFound()
    file = VIDEOS / name / (name + "." + ext)
    if not file.is_file():
        raise web.HTTPNotFound()
    disposition = "inline" if ext == "mp4" and request.query.get("play") == "1" else "attachment"
    mime = "video/mp4" if ext == "mp4" else "application/json"
    return web.FileResponse(file, headers={"Content-Type": mime,
                            "Content-Disposition": f'{disposition}; filename="{file.name}"'})


async def listing(request):
    names = sorted((p.name for p in VIDEOS.iterdir() if ID.fullmatch(p.name) and p.is_dir()), reverse=True)
    return web.json_response(names, headers={"Cache-Control": "no-store"})


async def delete_recordings(request):
    if request.headers.get("Origin") != "http://" + request.host:
        raise web.HTTPForbidden()
    names = await request.json()
    if not isinstance(names, list) or not names or not all(
        isinstance(name, str) and ID.fullmatch(name) for name in names
    ):
        raise web.HTTPBadRequest(text="Invalid recording selection")
    for name in dict.fromkeys(names):
        folder = VIDEOS / name
        hidden = VIDEOS / (".deleting-" + uuid.uuid4().hex)
        if folder.is_symlink():
            raise web.HTTPBadRequest()
        try:
            folder.rename(hidden)
        except FileNotFoundError:
            continue  # Another client already removed this recording.
        await asyncio.to_thread(shutil.rmtree, hidden)
    return web.Response(status=204)


async def maintenance():
    while True:
        await asyncio.sleep(1)
        if record.phase == "recording" and (camera.error or shutil.disk_usage(VIDEOS).free < MIN_FREE):
            try:
                await record.stop(stamp(), "storage_error", dict(keys))
            except Exception:
                logging.exception("Could not finalize recording")
            for client in clients.values():
                client["notice"] = "Recording stopped: storage error"
        await asyncio.to_thread(camera.idle)


async def update_motion():
    while True:
        now = time.monotonic()
        guard_pilot_motion(now)
        try:
            navigator.tick(now)
        except ValueError as exc:
            navigator.stop(str(exc))
        except Exception:
            logging.exception("Map navigation failed")
            navigator.stop("导航数据异常，已停车")
        owner = mapping.owner
        try:
            mapping.tick(now)
        except Exception:
            logging.exception("Mapping update failed")
            mapping.stop("paused", "建图数据异常")
        if owner and not mapping.owner:
            lift(owner, stamp(), "mapping_stopped")
        await asyncio.sleep(.05)


async def lifecycle(app):
    VIDEOS.mkdir(parents=True, exist_ok=True)
    mapping.restore()
    tasks = [asyncio.create_task(drive.run()), asyncio.create_task(lidar.run()),
             asyncio.create_task(maintenance()), asyncio.create_task(update_motion())]
    yield
    if navigator.owner:
        navigator.stop("服务已停止")
    if mapping.owner:
        mapping.stop("paused", "服务已停止，草稿已保留")
    auto.stop()
    if auto.task:
        auto.task.cancel()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.to_thread(mapping.flush)
    await asyncio.gather(*recording_tasks, return_exceptions=True)
    try:
        await record.stop(stamp(), "service_stop", dict(keys))
    finally:
        await asyncio.to_thread(camera.idle, True)


async def page(request):
    return web.FileResponse(ROOT / "index.html", headers={"Cache-Control": "no-store"})


app = web.Application()
app.cleanup_ctx.append(lifecycle)
app.add_routes([web.get("/", page), web.static("/static/", ROOT / "static"), web.get("/frame.jpg", frame), web.get("/control", socket),
                web.get("/ai/settings", ai_settings), web.post("/ai/settings", ai_settings), web.post("/ai/test", ai_settings),
                web.get("/recordings", listing), web.post("/recordings/delete", delete_recordings), web.get("/files/{name}.{ext}", downloads)])
if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)
