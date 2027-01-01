# Android 运行时

`android` 运行时把 APK 装进一个 Android 环境并启动、截图、注入输入。宿主是 Linux；Android 可以来自**已连接的设备/模拟器（adb）**、**waydroid 容器**、**redroid Docker 容器**或 **QEMU Android-x86 虚拟机**。这四者都不存在时，`lite` 后端仍能完整处理 APK（解析、安装记录、升级、回滚、卸载、图标提取），只是不能真正运行——它会明确返回 `runnable=false` 和可执行的 `hint`。

先用 `aisb doctor` 或 `system.doctor` 看每个后端的实时状态与提示。

| 后端 | 前置条件 | 真实执行 | 说明 |
| --- | --- | --- | --- |
| `adb` | platform-tools + 在线设备/模拟器 | ✅ | 最通用；也支持 `adb connect host:port` 连远端设备 |
| `waydroid` | 宿主内核 binder/ashmem + waydroid + 系统镜像，会话已启动 | ✅ | 本机容器，启动快；需要 root 完成初始化 |
| `redroid` | Docker 守护进程 + binderfs + 本地镜像 | ✅ | 纯 Docker 的 Android 容器，adb over TCP |
| `qemu` | `qemu-system-x86_64` + Android-x86 .qcow2 镜像 | ⚠️ 慢 | 无 KVM 时几乎不可用；有镜像才可用 |
| `lite` | 无 | ❌（仅暂存+分析） | 永远可用，自动兜底 |

## 选择后端

```bash
aisb sb create --runtime android                    # 自动选最佳可用后端，否则 lite
aisb sb create --runtime android --backend lite     # 显式 lite
aisb sb create --runtime android --backend adb --config '{"adb_serial":"emulator-5554"}'
aisb sb create --runtime android --backend redroid --config '{"redroid_port":5556}'
```

`auto` 的优先级：`adb`（有在线设备）→ `waydroid`（会话 RUNNING）→ `redroid`（Docker + binder + 镜像）→ `qemu`（可执行文件 + 镜像）→ `lite`。

## 通用流程

```text
sandbox.create {runtime:"android", backend:...}
pkg.install   {sandbox_id, source:"app.apk"}  或  pkg.install_b64 {sandbox_id, data_b64:"…", filename:"app.apk"}
pkg.launch    {sandbox_id, name:"app"}
android.screenshot {sandbox_id}                 # 返回 PNG（MCP 直接给图片）
android.input {sandbox_id, action:"tap", x:540, y:960}
android.input {sandbox_id, action:"swipe", x1:…, y1:…, x2:…, y2:…, duration_ms:300}
android.input {sandbox_id, action:"text", text:"hello world"}
android.input {sandbox_id, action:"key", keycode:"KEYCODE_HOME"}
sandbox.exec  {sandbox_id, cmd:"pm list packages"}   # 经 adb shell / waydroid shell
pkg.upgrade / pkg.rollback / pkg.uninstall
```

`android.input` 的 `action`：`tap`（x, y）、`swipe`（x1, y1, x2, y2, duration_ms）、`text`（text，空格会转换为 `%s`）、`key`（keycode，默认 `KEYCODE_HOME`）。坐标是设备像素。

`android.screenshot` 输出到沙箱 `workspace/screenshots/android_<ms>.png`，返回 `path/rel_path/size/sha256`，MCP 调用还附带 `image/png` 内容。

### APK 静态分析（所有后端都会做）

`pkg.install` / `pkg.inspect` 的 `meta` 中会包含：

- `package`（applicationId）、`version_code`、`version_name`、`min_sdk`、`target_sdk`
- `permissions[]`、`abis[]`、`dex_count`、`launch_activity`（启动 Activity 全名，如 `com.example/.MainActivity`）
- `label`（从 `resources.arsc` 解析引用得到的应用名）、`icon`（资源路径）
- `format="apk"`、`runnable`；lite 模式下还有 `staged`、`reason`、`install_hint`、`icon_workspace_path`

解析器是纯 Python（`aisb/packages/analyzers/axml.py` + `apk.py`），不依赖 aapt。

## 后端 1：adb（真机 / 模拟器 / 远端设备）

**安装 platform-tools**

```bash
sudo apt-get install -y android-tools-adb          # Debian/Ubuntu，或从 Google platform-tools 解压到 PATH
adb version
adb devices                                        # 状态应为 device
```

**连接**

- USB 真机：开启开发者选项与 USB 调试，`adb devices` 授权。
- 模拟器/云手机：`adb connect 192.168.1.50:5555`（端口按设备）。
- Android 11+ 无线调试：`adb pair <ip:port> <code>` 再 `adb connect`。

**配置**（`~/.aisb/config.json` 或 `sandbox.create` 的 `config`）

```json
{ "android": { "adb": "/usr/bin/adb", "adb_serial": "emulator-5554" } }
```

`android.adb_serial` 是全局默认；沙箱 `config.adb_serial` 优先。有多个设备又未指定时取第一个 `state=device` 的。

**aisb 实际执行的命令**

| 动作 | 命令 |
| --- | --- |
| 安装 | `adb -s S install -r -g <apk>`（要求输出含 `Success`） |
| 启动 | 有 `launch_activity` 时 `adb -s S shell am start -n <activity>`，否则 `monkey -p <pkg> -c android.intent.category.LAUNCHER 1` |
| 卸载 | `adb -s S uninstall <pkg>` |
| 截图 | `adb -s S exec-out screencap -p` → PNG |
| 输入 | `adb -s S shell input tap/swipe/text/keyevent …` |
| exec | `adb -s S shell <cmd>` |

**常见问题**

- `no online adb device`：`adb devices` 中设备状态不是 `device`（`unauthorized` 需在设备上确认调试授权；`offline` 执行 `adb kill-server && adb start-server`）。
- `adb install failed: INSTALL_FAILED_NO_MATCHING_ABIS`：设备 ABI 与 APK 的 `meta.abis` 不匹配（例如 x86 模拟器装 arm64-only 包）。
- `INSTALL_FAILED_OLDER_SDK`：APK `min_sdk` 高于设备 Android 版本。
- 首次启动慢：`pkg.launch` 返回后等 1–3 秒再 `android.screenshot`。

## 后端 2：waydroid

适用于内核启用了 **binder** 与 **ashmem**（或 memfd）的 Linux 主机，通常在带 GUI 的 Ubuntu 上体验最好；云主机需要内核模块支持。

```bash
# 参考官方文档 https://docs.waydro.id ；典型 Ubuntu 步骤：
sudo apt-get install -y curl ca-certificates
curl -s https://repo.waydro.id | sudo bash
sudo apt-get install -y waydroid
sudo waydroid init -s GAPPS        # 或 -s VANILLA
sudo systemctl enable --now waydroid-container
waydroid session start &           # 无 GUI 的宿主里会话同样需要处于 RUNNING
waydroid status                    # Session: RUNNING
```

`aisb doctor` 判定 `waydroid` 可用的条件是 `waydroid status` 退出码为 0 且输出含 `RUNNING`。

**aisb 实际执行的命令**

| 动作 | 命令 |
| --- | --- |
| 安装 | `waydroid app install <apk>` |
| 启动 | `waydroid app launch <package> [args…]` |
| 卸载 | `waydroid app remove <package>` |
| 截图 | `waydroid screenshot <path.png>` |
| exec | `waydroid shell <cmd>` |

**常见问题**

- `waydroid container is not running`：先 `sudo systemctl start waydroid-container` 并确保 `waydroid session start` 常驻；容器内需要 `binder_linux` 模块。
- 无 GUI 的云主机：若 waydroid 无法启动会话（依赖 SurfaceFlinger/GBM），请用 `redroid`（纯 Docker，无显示依赖）或 `adb` 连远端设备。
- `waydroid app launch` 成功但黑屏：给 5–10 秒冷启动时间；`waydroid logcat` 排查。

## 后端 3：redroid（Docker + binderfs）

redroid 是跑在 Docker 里的 Android 容器，不要求宿主有 GPU/显示，但要求内核有 **binderfs**（`grep binder /proc/filesystems` 应有 `binder`）并且 Docker 可用。

```bash
# 1) 内核模块（宿主机）
sudo modprobe binder_linux devices="binder,hwbinder,vndbinder"   # 或 binderfs
grep -w binder /proc/filesystems

# 2) 拉镜像
docker pull redroid/redroid:13.0.0_64only-latest

# 3) （可选）验证
docker run -d --privileged -p 127.0.0.1:5555:5555 redroid/redroid:13.0.0_64only-latest \
  androidboot.redroid_gpu_mode=guest androidboot.redroid_width=1080 androidboot.redroid_height=1920
```

`aisb doctor` 判定 `redroid` 可用的条件：`docker info` 成功 + `/proc/filesystems` 含 `binder` + 本地存在镜像（`docker image inspect`）。**首次使用前镜像必须已在本地**（或至少能 `docker pull`，因为 `sandbox.start` 时会尝试拉取，超时 900 秒）。

**aisb 实际行为**（`runtimes/android.py::_redroid_serial`）

1. 容器名 `aisb_redroid_<sandbox_id>`；不存在则 `docker run -d --privileged --name … -p 127.0.0.1:<port>:5555 <image> androidboot.redroid_gpu_mode=guest androidboot.redroid_width=1080 androidboot.redroid_height=1920`；已存在但停止则 `docker start`。
2. `adb connect 127.0.0.1:<port>`，每 3 秒轮询 `get-state` 与 `sys.boot_completed`，最长等待 120 秒。
3. 之后安装/启动/截图/输入/卸载都走这条 adb 连接（与 `adb` 后端相同）。

**配置**

```json
{
  "android": {
    "redroid_image": "redroid/redroid:13.0.0_64only-latest",
    "redroid_port": 5555
  }
}
```

沙箱级 `config.redroid_port` 优先。

**常见问题**

- `redroid container failed: …`：宿主没有 binderfs 或无法 `--privileged`；换 `waydroid`/`adb`/`lite`，或在支持 bind 的云主机（如带 binder 模块的 KVM 实例）运行。
- `redroid did not finish booting within 120s`：`docker logs aisb_redroid_<sid>` 查看；常见是镜像架构与本机不符（需要 x86_64 镜像）或内存不足。
- 拉取镜像很慢/超时：先手动 `docker pull`，或换内部镜像仓库。
- 端口冲突：给不同沙箱配不同 `redroid_port`。

## 后端 4：QEMU（Android-x86 / Bliss OS）

```bash
sudo apt-get install -y qemu-system-x86 qemu-utils
# 下载 Android-x86 或 Bliss OS 的 .qcow2 镜像（需要内置网络与 adb 调试）
```

```json
{
  "android": {
    "avd_image": "/data/images/android-x86.qcow2",
    "memory_mb": 4096,
    "adb_port": 5555,
    "boot_timeout": 240
  }
}
```

**aisb 实际行为**：首次需要设备时启动

```
qemu-system-x86_64 [-enable-kvm | -accel tcg] -m <memory_mb> -smp 2 -snapshot \
  -drive file=<avd_image>,format=qcow2,if=virtio \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:<adb_port>-:5555 \
  -display none -vga std
```

随后 `adb connect 127.0.0.1:<adb_port>`，在 `boot_timeout` 内轮询 `sys.boot_completed=1`。`sandbox.stop` 会向 QEMU 进程组发 SIGTERM 并把 `qemu_pid` 清空。

**注意**：没有 `/dev/kvm` 时纯 TCG 启动 Android-x86 通常需要数分钟甚至超时，不建议在无 KVM 的云主机上用于交互；仅适合离线验证。镜像需自行准备，aisb 不下载 Android 镜像。

## 后端 5：lite（默认兜底）

无需任何 Android 环境，`apt install` 都不用。适合：

- 让 AI **读懂**用户粘贴的 APK（包名、版本、权限、ABI、启动 Activity、应用名、图标提取到 `workspace/`）；
- 建立沙箱内的“已安装清单”并演练升级/回滚/卸载流程；
- CI 中验证 APK 分析与包生命周期。

行为：`pkg.install` 把 APK 复制到 `<sandbox>/blobs_stage/`，解析并写入 `packages` 表，`runnable=false`，`meta.install_hint` 给出启用真后端的方法。`pkg.launch`、`android.screenshot`、`android.input`、`sandbox.exec` 会返回 `E_RUNTIME_UNAVAILABLE` 并附带提示，不会假装成功。`pkg.upgrade` / `pkg.rollback` / `pkg.uninstall` 正常工作。

## 安全与资源提示

- adb 设备/模拟器是**共享**的：多个沙箱指向同一 `adb_serial` 会互相看到对方的应用。需要隔离时用 `redroid`（每沙箱一个容器，独立端口）或 `waydroid`。
- 安装时 `-g` 会授予所有运行时权限（便于自动化）；如不希望，可在调用前移除 `-g` 或改用无权限 APK。
- redroid 容器使用 `--privileged`，这是 binder/ashmem 在容器内工作的前提；不要在不可信多租户宿主上把 redroid 当作安全边界。
- APK 不会自动联网沙箱化：设备/容器的网络策略由宿主或 Android 自身控制。
