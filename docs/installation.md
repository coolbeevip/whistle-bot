# 安装树莓派控制台

参考平台为 Raspberry Pi 3 Model B、CSI OV5647 和带 Picamera2 的 64 位 Raspberry Pi OS 环境。上位机使用 Python 3.11 或更高版本。网页资源随源码提供，运行服务时无需 Node.js。

## 准备环境

在树莓派上检查摄像头，然后安装系统媒体依赖。

```sh
sudo apt update
sudo apt install avahi-daemon rpicam-apps python3-venv python3-picamera2 python3-av python3-simplejpeg python3-numpy python3-pil python3-serial ffmpeg
rpicam-hello --list-cameras
```

## 启动服务

从仓库根目录执行以下命令。用户服务使用固定的工作目录，复制时应保留整个目录，包括 `static/` 下的浏览器资源。

```sh
mkdir -p ~/whistle-rover/camera-preview ~/.config/systemd/user
cp -R raspberry-pi/. ~/whistle-rover/camera-preview/
python3 -m venv --system-site-packages ~/whistle-rover/venv
~/whistle-rover/venv/bin/pip install -r ~/whistle-rover/camera-preview/requirements.txt
sudo install -m 644 raspberry-pi/whistle-pilot.service /etc/avahi/services/whistle-pilot.service
sudo systemctl enable --now avahi-daemon
cp raspberry-pi/rover-camera.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now rover-camera
systemctl --user status rover-camera
```

在同一受信局域网的浏览器打开 `http://<树莓派主机名>:8080/`。当前服务监听本机所有接口，网页可直接控制底盘、录像和 AI 配置。树莓派需有权访问相机、串口与录像目录。连接 CP2102N 数据口后检查顶部的 Drive 状态；单独验证相机时可保持底盘离线。

X3 Pro 雷达的安装角由服务环境变量 `ROVER_LIDAR_YAW_DEG` 指定。从车头顺时针量到雷达零度方向，零度朝车头时用默认值 `0`，朝车尾时用 `180`。扫描图和四向距离共用这个角度。

本车的摄像头支杆位于车体方位 170° 至 172°，距雷达约 175 mm。在树莓派服务环境中设置 `ROVER_LIDAR_CAMERA_MAST=1` 可启用这处安装盲区，默认关闭。按车头顺时针计算，从 167°（含）到 175°（不含）的测距会忽略 160 mm 及以外的回波，距离更近的有效回波仍参与避障。建图会保留支杆阴影里的未知区域，直到从其他角度观测到。倒车及转向时，后方距离只反映能测到的障碍物。

Whistle Pilot 的「驾驶防碰撞」在树莓派上执行。首次运行和旧配置升级时默认开启。驾驶时每 50 毫秒检查一次，触发距离为 300 毫米加上按当前档位行驶半秒的距离。从该圈扫描开始超过 350 毫秒，或所需扇区没有有效回波时，保护也会触发。更新手机 App 时应同步更新车端服务。

自动探索使用 `ROVER_MAP_CLEARANCE_MM` 作为以定位中心计的车身净空半径，默认 200 mm。实车启用前请按照底盘外廓、雷达安装位置和停车余量核对此值，支持 100 至 1000 mm。无回波的区域保留为未知。建图期间，树莓派在内存中保留当前草稿的激光关键帧。小车经过同一处时，用附近关键帧的墙面校正里程计位姿。有可匹配的关键帧后，转向偏差较大时会先搜索航向再对齐墙面。无法对齐的扫描暂缓写入，自动探索会停车等待重新定位。

## 持久化数据

| 位置 | 内容 |
| --- | --- |
| `~/Videos/whistle-rover/` | 每段录像的 MP4、JSON 和录制中的临时目录。可用 `ROVER_RECORDINGS` 改变路径 |
| `~/.config/whistle-rover/` | 底盘偏好与可选 AI 服务凭据 |
| `~/.local/share/whistle-rover/maps/` | 已命名保存的雷达地图，可用 `ROVER_MAPS` 指定目录。建图时约每四秒更新一次草稿，暂停时立即写入。服务重启后可打开草稿继续建图。 |
| 浏览器本地存储 | 当前设备的预览、录像分辨率选择 |

升级时先结束驾驶任务并完成录像，再更新服务文件并执行 `systemctl --user restart rover-camera`。排查启动问题可运行 `journalctl --user -u rover-camera -n 50`。
