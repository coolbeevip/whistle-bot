# Whistle Pilot · 上位机控制器

面向树莓派 3B 的独立 Android 应用，使用 Capacitor 8、HTML、CSS 和 JavaScript。包名为 `io.whistlebot.pilot`，可与直连 ESP32 的 Whistle Bot 同时安装。

## 驾驶与地图

打开应用即进入横屏驾驶界面。每个主界面右侧都有菜单把手，点「驾驶」可回到摄像头和驾驶控件，点「地图」可查看建图选项和已保存地图列表。打开地图页时小车保持静止。历史巡检报告仍可从「记录」查看。

选择「手动遥控建图」，用左下方向键行驶。雷达扫描按车轮里程计的位置和朝向累积，灰色为未知，深色为障碍。底盘需要有效的轮式里程计及标定。点「结束建图」可命名保存。切换到驾驶、控制连接中断或定位丢失会停车保留草稿，回到地图页可继续。

选择「自动探索建图」后，小车沿已确认有净空的区域接近待探索区域。地图仍可拓展时可提前点「结束建图」；当前没有可达的待探索区域时自动进入草稿预览。打开原先关闭的房门后可点「继续探索」。

## 接上树莓派

1. 需要预览或录像时，先给树莓派断电，再将 OV5647 摄像头接到 CSI 排线座。当前相机配置使用 OV5647 NoIR 调校文件。树莓派 USB-A 用数据线连接 ESP32 的 UART 下载口。
2. 按[树莓派安装说明](../docs/installation.md)部署当前版本的 `raspberry-pi/` 并启动 `rover-camera` 服务。手机与树莓派加入同一受信局域网。
3. 在 Whistle Pilot 点「连接设备」，可点已保存地址、搜索并点选局域网设备，或输入树莓派的主机名或 IPv4 地址，例如 `raspberrypi.local`。默认端口为 8080。连接后可看相机预览、查看底盘状态，现场默认显示左下四个方向键。连接后，底盘在线、空闲且停稳时自动取得驾驶权，按住方向键移动，松手或滑出按键停车。右下角可选 G1 至 G4，每次连接默认 G1，对应轮速 0.20、0.40、0.60、0.80 m/s，受底盘速度上限约束。按住方向键时换档，下次按方向键才应用。换向需重新按键，停车后仍保留驾驶权，打开菜单或断开连接后释放。手机连续 500 毫秒未显示新帧时提示画面中断并禁用拍照，方向键仍可用。相机不可用时会独立重试。应用进入后台会断开，回到前台后手动连接。

## 数据如何流动

| 链路 | 实现 |
| --- | --- |
| 摄像头 → 手机 | 树莓派的 `camera.py` 使用 Picamera2 打开 CSI 相机，App 顺序请求 `GET /frame.jpg?width=640` 获取 JPEG 预览。 |
| 手机 → 树莓派 | App 通过 `/control` WebSocket 收取状态和时效票据，按住时发送 `down/hold`，松手发送 `up`。树莓派校验票据及控制权。 |
| 树莓派 → ESP32 | `chassis.py` 自动识别 CP2102N，通过 USB 串口握手并向 ESP32 申请驾驶权。按住续期中断或连接关闭会释放控制。 |
| 雷达 → 手机 | `lidar.py` 从 `ROVER_LIDAR_SERIAL` 指定的 X3 Pro 串口读取扫描包，按圈更新四个扇区的最近距离，单位为毫米，缺测用 `None`。服务通过 `/control` 状态中的 `lidar` 字段发布；首次测量前为 `unavailable`，超过一秒为 `stale`。当前仅展示距离。 |

手机端来源固定为 `http://whistle-pi.localhost`。树莓派只对上位机控制 WebSocket 增加这个来源，原网页继续使用同源连接。预览按 X-Frame 识别新帧。现有网页的录像和任务功能仍从浏览器控制台进入。

## 构建与验证

开发环境与 esp32-android 相同，使用 Node.js 22+、JDK 21 和 Android SDK 36。在本目录运行：

```sh
npm ci
npm run android:build
adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```

浏览器回归测试会启动本机联调服务。安装 Python 依赖 aiohttp 和 pyserial 后运行以下命令。可通过 PYTHON 选择虚拟环境中的解释器。

```sh
npx playwright install chromium
npm test
```

没有树莓派时，可以在开发机启动本地联调服务。它复用树莓派的 WebSocket 和相机 HTTP 处理代码，用测试图和内存底盘代替硬件。先在 Python 虚拟环境安装 `aiohttp`、`pyserial`，然后执行：

```sh
python test/demo.py --lidar
```

在开发机浏览器打开 `http://127.0.0.1:8080/`，输入 `127.0.0.1:8080` 即可试用。

用 USB 连接 Android 手机并执行 `adb reverse tcp:8080 tcp:8080`，在 App 中输入 `127.0.0.1:8080`。测试图和四向距离均为模拟数据。省略 `--lidar` 可检查雷达未接入状态。结束后按 Ctrl+C 并执行 `adb reverse --remove tcp:8080`。
