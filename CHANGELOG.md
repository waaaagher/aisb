# Changelog

## v0.4.0 (2027-01-02)

### 主机分级预算（`aisb/core/budget.py`）
- 新增主机分级：`host_profile()` 基于 cgroup 感知的有效资源把宿主分为 `small`（有效 vCPU ≤ 2 **或** 有效内存 ≤ 4608 MB）与 `standard`，并给出命中原因 `reasons` 与只读兼容层探测 `compat`（`proot` / `bwrap` / `qemu-x86_64` / `qemu-aarch64`）；检测结果进程内缓存，`system.host` / `sandbox.exec` 热路径保持亚毫秒级。
- 配置新增 `budget` 段：`enabled / only_small / profile_override / single_heavy / nice / nice_value / thread_cap / thread_env / wine_xvfb_screen`；`wine` 段新增 `xvfb_screen`。默认仅 `small` 主机自动启用，可通过 `profile_override` 复现测试或强制策略。
- `system.host` 返回新增 `budget` 字段（`active / profile / single_heavy / heavy_backends / heavy / nice / thread_env / emulator / wine`）；`system.doctor` 新增 `host.profile` 与顶层 `budget`，`notes` 增加说明；原有工具数量与字段保持兼容（仍为 64 个工具）。
- 沙箱命令预算：`linux/native`、`linux/rootfs`、`linux/docker`、`windows/wine` 子进程默认注入 `OMP_NUM_THREADS / OPENBLAS_NUM_THREADS / MKL_NUM_THREADS / NUMEXPR_NUM_THREADS=1`（用户显式 `env` 优先、`budget.thread_cap=false` 可关）；`linux/native`、`linux/rootfs`、`linux/docker`、`android/emulator`、`android/qemu`、`windows/qemu` 命令加 `nice -n 10`（可配/可关）。

### 重后端单实例锁
- 新增持久化准入锁（`AISB_HOME/run/heavy.json` + `heavy.lock` flock）：`android/emulator`、`android/qemu`、`android/waydroid`、`windows/qemu` 在小主机上同一 `AISB_HOME` 同时只允许一个存活实例；第二个实例启动/安装/启动 Waydroid 时返回 `E_BUSY`（409）并给出持有沙箱与释放提示。
- 启动后记录 `child_pid`，即使创建它的 CLI 进程退出仍以子进程存活为准；死进程或超过 120s 宽限期的启动中记录自动清理；`sandbox.stop` / `sandbox.delete`（`cleanup`）杀进程组并幂等释放，Popen 失败也释放；`android/emulator` 复用已在线模拟器不申请新锁。
- 所有重后端启动改为 `with open(log)` 关闭父进程日志句柄，修复句柄泄漏。

### Android Emulator / Windows QEMU 调优
- Android Emulator 预算：small 主机 guest 内存上限 `min(1024, 有效内存×25%)`（128 MB 向上取整、最低 512 MB）、vCPU 上限 2，启动 argv 由纯函数 `_build_emulator_argv` 组装（包含 `nice` 前缀、代理、快照参数、额外 flags）；模拟器环境注入线程上限；`doctor.android.backends[emulator]` 新增 `budget{profile,active,capped_memory,capped_cores,nice}`，`memory_mb/cores` 为预算后的实际值；沙箱 `config` 记录 `emulator_budget`。Android QEMU 同样受内存/核数/`nice`/锁约束。
- Windows QEMU：启动前申请重后端锁，small 主机默认 `-m 4096 -smp 2` 压到 `-m ≤ 1024 -smp ≤ 2` 并加 `nice`，实际值写入沙箱 `config` 并在 `sandbox.start` 返回；`cleanup` 停止 VM 并释放锁；无 qcow2 镜像时仍明确拒绝。

### Wine / Xvfb 调优
- 控制台 Wine 程序不再启动 Xvfb：`sandbox.exec`（`wine cmd /c`）、控制台 `pkg.launch`、静默 MSI 安装不包 `xvfb-run`；GUI 程序、EXE 安装器/卸载器与 `wineboot -i` 才使用虚拟 X 显示。
- Xvfb 降规格：small 主机 `xvfb-run` 与 `DisplayManager` 默认屏幕为 `800x600x16`（standard 仍为 `1280x800x24`），`xvfb-run` 追加 `-nolisten tcp`；支持 `wine.xvfb_screen` 显式覆盖；`WINEDLLOVERRIDES=mscoree,mshtml=;winemenubuilder.exe=d;winedbg.exe=d` 禁用菜单构建器与 Wine 调试器。

### 修复
- `Config._load()` 改为深拷贝默认配置：此前浅拷贝会让 `Config.set()` 修改嵌套默认段（如 `budget`、`network`）污染同进程后续 `Config` 实例。

### 测试与实测
- 新增 `tests/test_budget.py`（11 个用例）：主机分级/覆盖开关、线程环境变量与 `nice`、模拟器预算与 argv、`system.host`/`doctor` 预算字段、重后端锁冲突/陈旧恢复/释放、外部会话锁（Waydroid）、假 QEMU 的 `start → 重复 start 复用 → E_BUSY → stop → 再 start` 公开工具链路、Wine `_xvfb_prefix`/`_env` 断言。
- 本地（2 vCPU / 4032 MB，无 Wine / 无 Android SDK / 无 KVM）：`python3 -m unittest discover -s tests -t .` 为 **96 tests OK（skipped=5）**；`/usr/bin/python3.10` 与 `/opt/python3.12/bin/python3.12` 复跑同样 96 OK（skipped=5）；`bash scripts/smoke.sh` 通过。
- 本地热路径基准（15 次中位数，`doctor` 5 次；v0.3.0 → v0.4.0）：`system.host` 0.35 → 0.45 ms、`system.doctor` 46.9 → 48.3 ms、`sandbox.exec echo` 10.5 → 14.7 ms（+4.3 ms 来自 `nice` 额外一次 exec，`budget.nice=false` 可关闭）。
- 能力边界：本机没有 Wine、Android SDK emulator/AVD、真实 Windows qcow2，因此 Wine 真机行为需由 CI 的 `wine64 + xvfb` 作业验证，Android Emulator 真实冷启动耗时/内存曲线与 1 核 vs 2 核 TCG 对比、Windows QEMU 真实 VM 启动均未在本地实测；重后端锁仅覆盖单个 `AISB_HOME`，不是跨主机/集群分布式锁；预算策略只做进程级限控与参数选型，不创建 cgroup、不承诺硬性内存隔离。P1（`proot` 自动回退、`qemu-user`、快照预热、持久 shell、`system.metrics`）未实现，UEFI/GPU 固件修改明确不做。详见 `docs/RESOURCE_BUDGET.md`。

## v0.3.0 (2027-01-02)

### 速度优化
- **子进程启动去掉 `preexec_fn` 慢路径**：`aisb/runtimes/proc.py` 优先用 util-linux `prlimit --core=0 --fsize=… --nofile=4096 -- <argv>` 作为 exec 前缀并配合 `start_new_session=True`，保留原有 rlimit 与进程组超时杀灭语义，同时避免 `preexec_fn` 强制 fork + 子进程 Python 回调（并消除 Python 3.12 多线程下 `preexec_fn` 的隐患）；宿主缺少 `prlimit` 时自动回退原实现，缺少可执行文件仍抛 `FileNotFoundError`。
- **Android Emulator 自动核数**：`android.emulator_cores` 默认改为 `None`（自动按有效 CPU/内存取 1–4 vCPU），新增 `-netdelay none -netspeed full` 降低模拟器网络延迟；`doctor` 的 `android.backends[emulator]` 增加 `cores / host_cpus`。
- **按 cgroup 有效资源选型**：模拟器 guest 内存（`_suggest_emulator_memory`）与核数改读 cgroup 感知的有效内存/CPU，容器限额为 4 GB 的云主机不会再按物理内存误判。

### Linux 云主机适配
- 新增 `aisb/core/hostinfo.py`：读取 cgroup v2（`memory.max` / `cpu.max`）与 v1（`memory.limit_in_bytes` / `cfs_quota_us`）、`os.sched_getaffinity`、容器运行时（docker/podman/kubepods/containerd/lxc）、DMI 云厂商/产品名、`/dev/kvm` 与 binder 设备。
- 新增工具 `system.host` 返回主机快照；`system.doctor` 的 `host.resources` 附带同一快照（`cpu_count`、`memory_mb`、`memory_physical_mb`、`memory_cgroup_mb`、`cpu_quota`、`container`、`cloud` 等）。

### 联网组件（`net.*`）
- 新增 `aisb/net.py`：零第三方依赖的 `NetProxy`（`ThreadingHTTPServer`，默认绑定 `127.0.0.1` 随机端口）支持普通 HTTP 代理请求与 `CONNECT` 隧道，带 `allow_hosts` 后缀白名单、默认拦截私有/回环/链路本地/保留地址（`block_private=true`）、全局限流、转发字节与拒绝计数。
- 新增 `NetManager` 与工具：`net.status`（主机快照 + 代理状态 + 各运行时访问宿主的端点提示：linux/wine `127.0.0.1`、Android Emulator guest `10.0.2.2` / DNS `10.0.2.3`、adb `adb reverse`）、`net.proxy_start` / `net.proxy_stop`、`net.fetch`（从云主机侧发起 HTTP/HTTPS，跟随重定向时逐跳重新校验目标地址，默认拒绝私有地址，可用 `allow_private=true` 访问本机/内网服务；`max_bytes` 截断、`elapsed_ms`、文本或 `body_b64`）。
- `sandbox.exec` 新增 `proxy` 参数：为本次命令注入 `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY`（代理未启动时按需拉起）。Android Emulator 在宿主代理运行时自动追加 `-http-proxy <url>`（`android.emulator_use_proxy`，默认 `true`）。
- 配置新增 `network` 段：`proxy_bind / proxy_port / proxy_allow_hosts / proxy_block_private / fetch_allow_private / fetch_max_bytes`；`AppContext.close()` 会停止代理。

### 测试与边界
- 新增 `tests/test_net_host.py`（13 个用例）：cgroup v1/v2 解析、内存/核数建议阈值、主机快照字段、代理策略、本地回环代理转发与拒绝（含 `CONNECT` 403 原始请求）、`net.fetch` 策略与 POST、`sandbox.exec(proxy=true)` 环境注入、`system.host` / `doctor.host.resources`、`prlimit` 子进程路径与超时杀进程组。
- 本地执行 `python -m unittest discover -s tests -t .`：85 tests OK（skipped=5，为无 Wine GUI / rootfs chroot 等宿主条件项）。所有网络用例只访问 `127.0.0.1` 本地测试服务器，不依赖外网；真实公网抓取与真实云主机代理转发未在本机实测。
- 能力边界：`net.fetch` 仅支持 HTTP/HTTPS，不支持认证代理链、SOCKS、gRPC/WebSocket 隧道升级；`CONNECT` 只做 TCP 隧道不做 TLS 中间人；`sandbox.exec(proxy=true)` 依赖命令自身遵循代理环境变量（不遵循的程序仍走原网络路径）。

## v0.2.2 (2027-01-02)

### 修复
- **CI Wine GUI 作业**：GitHub-hosted `ubuntu-24.04` runner 上 Wine 进程与 wineserver 均存活、Xvfb 正常，但 MessageBox 窗口从未映射到虚拟显示（无头 runner 的已知限制，与 v0.2.1 无关，v0.1.0 起同样失败）。`tests/test_wine_gui.py` 的交互式 GUI 用例改为**显式 opt-in**（`AISB_TEST_WINE_GUI=1`），默认跳过并说明原因；Wine 控制台用例与其余 72 个测试保持执行。
- 清理临时调试文件（`ci-debug.txt`、`.github/workflows/ci-debug.yml`）与临时调试 Release `ci-log`。

## v0.2.1 (2027-01-02)

### 修复
- **CI（GitHub Actions ubuntu-24.04）Unit tests 全挂的根因**：Ubuntu 24.04 默认用 AppArmor 限制非特权用户命名空间，`unshare --pid/--net` 返回 `Operation not permitted`，此前 `tests/test_sandbox.py` 硬性断言 `isolation` 含 `pid`/`net` 导致 3 个 job 全部失败（v0.1.0 的 CI 同样失败）。
- **`linux/native` 诚实降级 + 网络隔离 fail-closed**：`unshare` 不可用时 `system.doctor` 的 `native` 后端新增 `isolation: []` 字段并在 `hint` 中说明原因（AppArmor 限制）与放开方式（root 执行 `sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`）；此时 `sandbox.exec` 若显式传 `network=false` 会直接返回 `E_BACKEND`，不再静默在真实网络下执行命令。
- 测试同步：`tests/test_sandbox.py` 启动时探测 userns 能力——可用时保持原有 pid/net 命名空间断言；受限时校验披露字段与 fail-closed 行为，两种宿主均能通过。本地（受限容器）`python -m unittest discover -s tests -t .` 仅剩依赖 CI 预先编译的 `examples/*.exe` 的 2 个用例需在 CI 构建后执行；`scripts/smoke.sh` 通过。

## v0.2.0 (2027-01-01)

### 新增运行时
- **Android `emulator` 后端（无 KVM 云主机可用）**：aisb 按需拉起 Android Emulator AVD（无 `/dev/kvm` 时自动注入 `ANDROID_I_WANT_MY_TCG=yes` 并 `-accel off` 走 QEMU TCG，`-no-window -no-audio -no-boot-anim -no-snapshot -gpu swiftshader_indirect`），`adb start-server` 后轮询 `emulator-<port>` 的 `sys.boot_completed=1`（`android.boot_timeout`，默认 600 s），随后复用 adb 后端的安装/启动/截图/输入/exec；`sandbox.stop` 杀进程组。`android.emulator / emulator_avd / emulator_avd_home / emulator_sdk_root / emulator_memory_mb / emulator_cores / emulator_gpu / emulator_flags / accel / boot_timeout` 可配，未配置时自动在 SDK 目录与 `~/.android/avd` 查找。`auto` 优先级变为 `adb → emulator → waydroid → redroid → qemu → lite`。
- **`kylin` 运行时（银河麒麟 / openKylin）**：继承 `linux` 运行时，三种后端 —— `rootfs`（chroot 进麒麟 rootfs，`prepare` 读 `/etc/os-release`、`/etc/kylin-release`、`/etc/openkylin-release`、`/etc/kylin-version` 识别并把 `PRETTY_NAME` 写入 `config.rootfs_os`）、`native`（麒麟 ELF / RPM 载荷解到 `<sandbox>/root` 后在宿主用户态执行）、`lite`（暂存 + 分析）。新增纯 Python RPM 解析/解包器 `aisb/packages/analyzers/rpm.py`（RPM lead + signature/main header tags + newc cpio payload，支持 gzip/xz/zstd，拒绝 `..` 路径穿越与 symlink 逃逸，2 GiB 解包上限），并接入 `sniff_format`/`analyze_package`。
- **`harmony` 运行时（纯血鸿蒙 HarmonyOS NEXT）**：`hdc` 后端（`hdc list targets` 探测；`hdc -t <serial> install -r <hap>`、`shell aa start -a <ability> -b <bundle>`、`shell bm uninstall -n <bundle>`、`shell snapshot_display -f …` + `file recv` 截图、`shell uitest uiInput click/swipe/inputText/keyEvent` 输入、`shell`）与 `lite` 后端（暂存 + 分析，明确 `runnable=false`，因为 HarmonyOS NEXT 无公开 x86 模拟器/容器）。新增纯 Python HAP 解析器 `aisb/packages/analyzers/hap.py`：读 `module.json`（以及 FA 旧模型的 `config.json`）与 `pack.info`，输出 bundleName、versionName/Code、min/target API、abilities、mainElement→`launch_activity`、permissions、deviceTypes、ABIs、native libs、`$string:` 应用名从 `resources/**/element/string.json` 解析、`$media:` 图标提取到沙箱 workspace（`icons/hap_icon.*`）。
- **Android `qemu` 后端加固**：`android.qemu_bin / accel(auto|kvm|tcg) / smp / memory_mb / boot_timeout(默认 600)`；TCG 使用 `-accel tcg,thread=multi`；每轮循环 `adb connect` 重连（Android-x86 启动中 adbd 会掉线）；进程退出立即报错并指向日志。

### 宿主准备脚本
- `scripts/setup_android_host.sh`：无需 root 的 Android 宿主准备 —— 复用或下载 Android SDK（emulator / platform-tools / `system-images;android-30;google_apis;x86_64`，缺 Java 时装 Temurin JRE 17 到 `~/opt/jre17`）、在支持 POSIX 文件锁的目录（默认 `/tmp/aisb-avd`）创建并调优 AVD（1536 MB / 2 核 / 540×960@240dpi / swiftshader_indirect）、写入 `~/.aisb/config.json`、打印 `aisb doctor` 结果。Google APIs 镜像带 `libndk_translation`，可安装含 `arm64-v8a` native 库的 APK（default 镜像会 `INSTALL_FAILED_NO_MATCHING_ABIS`）。

### 优化（2027-01-02）
- **按宿主内存自动选择模拟器 guest 内存**：`android.emulator_memory_mb` 默认改为 `auto`（`None`）——宿主 ≥7 GB 取 2048 MB、≥5 GB 取 1536 MB、更小取 1024 MB，沙箱级 `memory_mb` 或显式 `emulator_memory_mb` 优先；`doctor` 的 `android.backends[emulator]` 新增 `memory_mb / host_memory_mb / snapshot` 字段，启动 argv 与沙箱配置记录实际取值。4 GB 宿主上默认不再把 2 GB guest 压进 4 GB 内存（此前是触发 OOM 的主要原因）。
- **复用已在线模拟器**：`_emulator_serial` 在拉起新进程前先探测 `emulator-<port>` 是否已经 `device` 且 `sys.boot_completed=1`；若已有模拟器（另一个沙箱或 pid 记录丢失后残留）则直接复用并标记 `emulator_reused=true`，不再重复启一个 AVD 抢内存。
- **实测状态更新**：用户在自备环境报告 `pkg.install → launch → screenshot` 端到端测试通过（2027-01-02）；本仓库开发机（4 GB / 无 KVM 容器）仍以“冷启动到 `boot_completed=1` 已实测、安装阶段受宿主 4 GB 内存限制未跑通”为可复现边界，建议 4 GB 宿主按上一条使用自动内存或显式设 `emulator_memory_mb=1024`。
- 单元测试同步新增 `_suggest_emulator_memory` 阈值与 doctor 字段断言（`tests/test_harmony_kylin.py`，14 passed / 1 skipped）。

### 本版实测状态（诚实边界）
- **已验证**：`aisb doctor` 识别 `emulator` 后端（`available=true, accel=tcg`）；`scripts/setup_android_host.sh` 在无 root 的云主机上成功创建 AVD 并写入配置；`aisb sb create --runtime android` 自动选中 `emulator` 并由 aisb 拉起 TCG 模拟器；冷启动到 `sys.boot_completed=1` 多次实测成功（约 6–8 分钟，guest RAM 1024–2048 MB）；修复了 adb install 要求 `.apk` 后缀的问题（CAS blob 无后缀，现复制到 `blobs_stage/<name>.apk` 再安装）。
- **尚未完成端到端**：`pkg.install` 在 TCG 模拟器上未跑通——当前 4 GB 内存宿主上模拟器 RSS 涨到约 3–3.5 GB，触发宿主 OOM/会话回收，安装阶段 `adb install` 报 `Failure calling service package` / `Can't find service: package`。更稳妥的路径是提高宿主内存（≥8 GB）或使用带 KVM 的宿主/真机；`snapshot` 配置（`android.emulator_snapshot`）与 `scripts/setup_android_host.sh` 已就绪但快照保存未在本机成功。
- **单元测试**：新增 `tests/test_harmony_kylin.py` 覆盖 HAP/RPM 解析器（图标/应用名解析、路径穿越拒绝、坏包安全）、`harmony`（lite + fake hdc 命令链）、`kylin`（lite + native 真实执行 RPM 载荷 + rootfs 夹具）以及 Android `_stage_apk` 与 emulator 探测；`pytest` 结果 64 passed / 2 failed（Linux 网络隔离测试，宿主 `unshare --net` 行为导致，与本次改动无关）/ 5 skipped（含需 root 的 rootfs chroot）。
- **未实测**：`android/adb` 真机、`waydroid`、`redroid`、`android/qemu`；`harmony/hdc` 仅 fake hdc；`kylin/rootfs` 的 chroot 执行需 root。

## v0.1.0 (2027-01-01)

首个公开版本，MIT 许可。

### 核心能力
- **AI 原生接口**：59 个自描述 JSON 工具，统一通过 MCP stdio、HTTP JSON、CLI 暴露；`system.manifest` / `system.tools` / `system.read_source` 向 AI 开放实现源码与文件行号指针。
- **Linux 云主机承载多系统沙箱**：
  - `linux`: `native`（非特权命名空间）、`rootfs`（chroot，支持 busybox / Alpine / Debian）、`docker`（持久容器）。
  - `windows`: `wine`（私有 WINEPREFIX、EXE/MSI/ZIP/BAT 静默安装、Xvfb GUI）、`qemu`（VM 骨架）、`lite`（PE 分析）。
  - `android`: `adb` / `waydroid` / `redroid` / `qemu`（需宿主机与镜像支持）、`lite`（纯 Python AXML/ARSC APK 解析与完整包生命周期）。
- **安装包全生命周期**：路径 / URL / 直接粘贴 base64；自动格式嗅探（APK/EXE/MSI/DEB/AppImage/tar.gz/zip）、升级、回滚、卸载、幂等重装、失败自动回滚；SHA-256 CAS 内容寻址存储。
- **无头 GUI 自动化**：Xvfb + 截图（PNG/MCP image content）+ 坐标点击/输入/按键/窗口列表。
- **AI 记忆库**：SQLite WAL + FTS5 trigram + 哈希向量 RRF 混合检索、命名空间、TTL、上下文 token 预算、关联、导入导出。
- **快照**：打包沙箱目录与包表为 tar.gz（哈希校验，可选包含记忆），原子恢复。
- **审计事件**：`events.tail` 按前缀过滤 `sandbox.*` / `package.*` / `memory.*` 等事件。

### 本版实测覆盖
Linux `native` / `rootfs`、Windows `wine`（控制台与真实 GUI 点击/截图）、`android/lite`、包生命周期、快照、记忆库、MCP stdio、HTTP API、CLI、57 个单元测试与 `scripts/smoke.sh`。

### 已知限制
`android` 的 `adb`/`waydroid`/`redroid`/`qemu`、`linux/docker`、`windows/qemu` 因当前宿主缺少设备、binder 或镜像，仅完成代码路径与能力探测，未在本机做真实执行验证；详见 [README.md](README.md) 能力矩阵与 [docs/SECURITY.md](docs/SECURITY.md)。
