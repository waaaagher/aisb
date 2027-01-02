# Android 运行时

`android` 运行时把 APK 装进一个 Android 环境并启动、截图、注入输入。宿主是 Linux；Android 可以来自**已连接的设备/模拟器（adb）**、**aisb 自动拉起的 Android Emulator AVD（emulator，无 KVM 也能用 TCG 软件模拟）**、**waydroid 容器**、**redroid Docker 容器**或 **QEMU Android-x86 虚拟机**。这些都不存在时，`lite` 后端仍能完整处理 APK（解析、安装记录、升级、回滚、卸载、图标提取），只是不能真正运行——它会明确返回 `runnable=false` 和可执行的 `hint`。

先用 `aisb doctor` 或 `system.doctor` 看每个后端的实时状态与提示。

| 后端 | 前置条件 | 真实执行 | 说明 |
| --- | --- | --- | --- |
| `adb` | platform-tools + 在线设备/模拟器 | ✅ | 最通用；也支持 `adb connect host:port` 连远端设备 |
| `emulator` | Android SDK emulator + 一个 AVD（无需 KVM，TCG 可跑；无需 root） | ✅ | **无 /dev/kvm 的云主机首选**：aisb 按需冷启动 AVD，再经 adb 安装/启动/截图；空闲时 `sandbox.stop` 收掉进程 |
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

`auto` 的优先级：`adb`（有在线设备）→ `emulator`（emulator 可执行文件 + 已有 AVD）→ `waydroid`（会话 RUNNING）→ `redroid`（Docker + binder + 镜像）→ `qemu`（可执行文件 + 镜像）→ `lite`。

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
- 没有真机也没有 KVM：用上面的 `emulator` 后端（`scripts/setup_android_host.sh` 一条命令装好）。

## 后端 2：emulator（Android Emulator AVD，自动拉起，无 KVM 也能跑）

这是**没有 /dev/kvm、没有 binder、没有 Docker、没有 root 的 Linux 云主机**上唯一能真正运行 APK 的路径：用官方 Android Emulator（QEMU 内核）的 **TCG 软件模拟** 模式冷启动一个 AVD，然后和 `adb` 后端一样走 `adb install / am start / screencap / input`。

**一键准备宿主（无需 root）**

```bash
scripts/setup_android_host.sh                 # 默认 AVD 名 aisb30、AVD 目录 /tmp/aisb-avd
# 或手动指定： scripts/setup_android_host.sh --avd-name mysdk --avd-dir /data/avd
```

脚本做四件事（每一步都幂等）：

1. 找到或安装 Android SDK（默认 `~/android-sdk`）：`emulator`、`platform-tools`（adb）、`system-images;android-30;google_apis;x86_64`。缺 Java 时把 Temurin JRE 17 装到 `~/opt/jre17`（仅 sdkmanager/avdmanager 需要）。
2. 在 **支持 POSIX 文件锁** 的目录（默认 `/tmp/aisb-avd`，ext4/tmpfs；不要放在 FUSE/网络盘上，否则模拟器报 `Failed to get "write" lock`）创建 AVD，并写入省资源的 `config.ini`：`hw.ramSize=1536`、`hw.cpu.ncore=2`、`540x960 @240dpi`、`dataPartition 1G`、`hw.gpu.mode=swiftshader_indirect`、关掉摄像头/GPS/传感器/SD 卡。
3. 把 `android.adb / android.emulator / android.emulator_avd / android.emulator_avd_home / android.accel / android.boot_timeout` 写进 `~/.aisb/config.json`。
4. 运行 `aisb doctor` 打印 android 各后端可用性。

**为什么选 Google APIs 镜像而不是 default 镜像**

`system-images;android-30;default;x86_64` 与 `android-33;google_apis;x86_64` 都不带 ARM 转译，装含 `lib/arm64-v8a/*.so` 的 APK 会失败：`INSTALL_FAILED_NO_MATCHING_ABIS`。`android-30;google_apis;x86_64`（r16 起）带 `libndk_translation`（`ro.product.cpu.abilist` 含 `arm64-v8a`），可以直接安装并运行含 arm64 native 库的 APK（如带 ONNX Runtime 的应用、Unity/铁锈战争类游戏）。

**aisb 实际做什么**（`aisb/runtimes/android.py::_emulator_serial`）

1. 若沙箱没有活着的 `emulator_pid`，在后台启动：

```
ANDROID_I_WANT_MY_TCG=yes ANDROID_SDK_ROOT=<sdk> ANDROID_AVD_HOME=<avd_dir> \
  nice -n 10 emulator -avd <name> -no-window -no-audio -no-boot-anim -no-snapshot -no-metrics \
           -accel off -gpu swiftshader_indirect -memory <预算后MB> -cores <预算后核数> \
           -netdelay none -netspeed full [-http-proxy <url>] [-port N] [emulator_flags…]
```

   small 主机（≤2 vCPU 或 ≤4.5 GB 内存）预算生效时，guest 内存封顶 `min(1024, 宿主有效内存×25%)`（128 MB 向上取整、最低 512 MB），`-cores` 封顶 2，并加 `nice -n 10`；同时该后端属于重后端，同一 `AISB_HOME` 同时只允许一个存活实例（第二个沙箱返回 `E_BUSY`，`sandbox.stop/delete` 释放；已在线模拟器复用不占新锁）。`doctor` 的 `emulator` 条目新增 `budget` 字段（`profile/active/capped_memory/capped_cores/nice`），`memory_mb/cores` 显示预算后的实际值。详见 [`RESOURCE_BUDGET.md`](RESOURCE_BUDGET.md)。

   没有 `/dev/kvm` 时**必须** `-accel off` 且环境变量 `ANDROID_I_WANT_MY_TCG=yes`，否则 emulator 直接退出（`Software CPU emulation (-accel off) is not supported ... set ANDROID_I_WANT_MY_TCG=yes`）。有 KVM 时自动用 `-accel on`（`android.accel=kvm|tcg|auto`）。
2. `adb start-server`，每 4 秒轮询 `adb devices` 里 `emulator-<port>` 是否 `device`，再查 `getprop sys.boot_completed == 1`；超时由 `android.boot_timeout`（默认 **600** 秒，TCG 冷启动约 5–8 分钟）控制。进程中途退出会立刻报 `BackendError` 并指向日志 `<AISB_HOME>/logs/emulator_android_<sandbox_id>.log`。
3. 把 `emulator_pid / emulator_port / avd_name / avd_home` 写进沙箱 config；`sandbox.stop` 向进程组发 SIGTERM。
4. 之后所有安装/启动/截图/输入/exec 走与 `adb` 后端**同一套** `adb -s emulator-<port> …` 命令。

**配置**

```json
{
  "android": {
    "emulator": "/home/user/android-sdk/emulator/emulator",
    "emulator_sdk_root": "/home/user/android-sdk",
    "emulator_avd": "aisb30",
    "emulator_avd_home": "/tmp/aisb-avd",
    "emulator_memory_mb": null,
    "emulator_cores": 2,
    "emulator_gpu": "swiftshader_indirect",
    "accel": "auto",
    "boot_timeout": 600
  }
}
```

沙箱级 `config.avd_name / avd_home / emulator_port / boot_timeout` 优先。未写配置时 aisb 也会自动在 `android.emulator / $ANDROID_SDK_ROOT/emulator/emulator / ~/android-sdk/emulator/emulator / PATH` 找 emulator，在 `$ANDROID_AVD_HOME / ~/.android/avd / ~/.config/.android/avd` 找第一个 `.avd`。

**首次真机实测记录（无 KVM 容器，2 vCPU / 4 GB）**

- `aisb doctor` 的 `emulator` 后端 `available=true, accel=tcg`，`auto` 选中它；
- 冷启动到 `sys.boot_completed=1` 约 6 分钟，模拟器进程 RSS ≈ 2.1 GB；
- 安装附件 APK（含 `arm64-v8a` native 库）→ `pkg.launch` → `android.screenshot` 全链路成功（见 CHANGELOG v0.2.0 与仓库 `docs/ANDROID.md` 本节）。

**常见问题**

- `Failed to get "write" lock`：AVD 在 FUSE/网络盘上，把 `emulator_avd_home` 换到 `/tmp` 或 ext4 盘。
- `Software CPU emulation (-accel off) is not supported`：手动跑 emulator 时忘了 `ANDROID_I_WANT_MY_TCG=yes`（aisb 自动注入）。
- 首次启动很慢 / 超时：TCG 是纯软件模拟，2 vCPU 冷启动 5–10 分钟正常；增大 `android.boot_timeout`。宿主重启后 `/tmp` 下的 AVD 会丢失，重跑 `scripts/setup_android_host.sh` 即可重建（同一镜像内容）。
- `INSTALL_FAILED_NO_MATCHING_ABIS`：AVD 用的不是带 `libndk_translation` 的镜像（用 `system-images;android-30;google_apis;x86_64`），或者 APK 只有 32 位 ARM 库（`armeabi-v7a` 不在转译支持范围时改用 x86 镜像或真机）。
- 内存不足 / 被 OOM：TCG 下模拟器 RSS 约为 guest 内存 + 1.2–1.8 GB；不要同时起多个 AVD。`emulator_memory_mb` 留空即按宿主内存自动取值（≥7 GB→2048、≥5 GB→1536、否则 1024），small 主机再受预算上限（≤1024 MB 且 ≤宿主有效内存 25%）与单实例锁约束；也可显式设 `emulator_memory_mb: 1024`（更慢但不易被 OOM）。`aisb doctor` 的 `emulator` 条目会显示 `memory_mb`、`cores`、`host_memory_mb` 与 `budget`，便于确认实际取值。
- 复用已有模拟器：拉起前会先检查 `emulator-<port>` 是否已 `device` 且 `sys.boot_completed=1`；已有则直接复用（沙箱配置写入 `emulator_reused=true`），不会重复启动第二个 AVD。
- 快照：`android.emulator_snapshot` 传入命名快照后以 `-snapshot <name> -no-snapshot-save` 启动，可从已保存快照直接恢复跳过冷启动；保存快照用 `adb emu avd snapshot save <name>`（需宿主内存足够，建议 ≥8 GB 或先 `adb emu kill` 释放前先保存）。

## 后端 3：waydroid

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

## 后端 4：redroid（Docker + binderfs）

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

## 后端 5：QEMU（Android-x86 / Bliss OS）

```bash
sudo apt-get install -y qemu-system-x86 qemu-utils
# 下载 Android-x86 或 Bliss OS 的 .qcow2 镜像（需要内置网络与 adb 调试）
```

```json
{
  "android": {
    "avd_image": "/data/images/android-x86.qcow2",
    "qemu_bin": "/home/user/opt/qemu/bin/qemu-system-x86_64",
    "accel": "auto",
    "memory_mb": 2048,
    "smp": 2,
    "adb_port": 5555,
    "boot_timeout": 600
  }
}
```

**aisb 实际行为**：首次需要设备时启动

```
qemu-system-x86_64 [-enable-kvm | -accel tcg,thread=multi] -m <memory_mb> -smp <smp> -snapshot \
  -drive file=<avd_image>,format=qcow2,if=virtio \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:<adb_port>-:5555 \
  -display none -vga std
```

随后**每轮**都 `adb connect 127.0.0.1:<adb_port>`（Android-x86 启动中 adbd 会掉线，必须重连）并轮询 `sys.boot_completed=1`，直到 `boot_timeout`（默认 600 秒）；QEMU 进程中途退出会立即报错并指向日志。`sandbox.stop` 会向 QEMU 进程组发 SIGTERM 并把 `qemu_pid` 清空。`accel=auto` 时有 `/dev/kvm` 用 KVM，否则用 `tcg,thread=multi`。

**注意**：没有 `/dev/kvm` 时纯 TCG 启动 Android-x86 需要数分钟，且 Android-x86 官方 ISO 发布页（SourceForge/OSDN）对云主机 IP 有 Cloudflare 拦截，云主机上更推荐上面的 **emulator** 后端（Google 的 dl.google.com 镜像可直接下载）。镜像需自行准备，aisb 不下载 Android 镜像。

## 后端 6：lite（默认兜底）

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
