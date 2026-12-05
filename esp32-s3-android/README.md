# ESP32-S3 Android 应用

Whistle Bot 使用 Capacitor 8 打包，手机通过 WebSocket 直连小车，支持四向驾驶、定距与定角动作、标定、遥测和 Wi-Fi 设置。Android Studio 工程在 `android/`，应用内界面的源文件在 `www/`。

## 构建与安装

构建需要 Node.js 22 或以上、JDK 21 和 Android SDK 36。从仓库根目录运行以下命令。安装时请连接已开启 USB 调试的手机。

```sh
cd esp32-s3-android
npm ci
npm run android:build
adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```

修改界面后再次构建即可打包。使用 Android Studio 时，先运行 `npm run android:sync`，再打开 `android/` 并运行应用。

## 连接小车

打开 **Whistle Bot** 会先看到已添加的小车。在 **Add** 中可连接小车热点并识别车辆，也可以在同一家庭 Wi-Fi 下点 **Search**，从结果中点选目标车。热点识别后可直接添加并驾驶，或继续设置 2.4 GHz 家庭网络。配置完成后将手机切到同一网络，点 **Find this rover** 核对身份。同一辆车的热点和家庭 Wi-Fi 可以各保存一张卡片。卡片顶部显示网络名，底部显示车辆标识。家庭 Wi-Fi 的旧地址失效时，App 通过 mDNS 查找并核对同一辆车。

首次配置与热点恢复见[控制器指南](../docs/controller.md)。触控回归测试与真机检查见[验收说明](../docs/controller-acceptance.md)。

同车多手机使用时，需配套支持 `exclusive_ws` 的 ESP32 固件。第一部手机退出后，第二部手机可重新点选。

在驾驶或设置页点 **Rovers** 返回选车。驾驶中需确认 **Stop and return**，待小车反馈停稳且控制权已释放后返回。断线时可手动重连原车，或在现场确认停稳后返回。标定期间先完成保存或取消，再返回选车。
