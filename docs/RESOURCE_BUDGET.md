# 主机分级预算与重后端限控（v0.4.0 P0）

`aisb` 常部署在 2 vCPU / 4 GB 的云主机或云电脑上：兼容层（`linux/native`、`linux/rootfs`、`windows/wine`、`kylin`、`android/lite`、`android/adb`）可以轻松运行，但 Android Emulator、Android QEMU、Waydroid 和 Windows QEMU 虚拟机属于**重后端**，每个都要占用数 GB 内存或整机 CPU。v0.4.0 的 P0 把这些约束做成显式、可观测、可配置的策略，而不是依赖运行者自觉。

实现位置：`aisb/core/budget.py`（纯标准库）。查看当前策略：

```bash
aisb system.host          # 或 MCP/HTTP 调用 system.host：{host, budget}
aisb doctor               # host.profile + 顶层 budget 字段
```

## 1. 主机分级

`host_profile()` 基于 cgroup 感知的有效资源（`aisb/core/hostinfo.py`）判定：

| profile | 条件（满足任意一条） | 默认策略 |
| --- | --- | --- |
| `small` | 有效 vCPU ≤ 2 **或** 有效内存 ≤ 4608 MB | 预算策略自动启用（`budget.only_small=true`） |
| `standard` | 有效 vCPU > 2 **且** 有效内存 > 4608 MB | 预算策略默认不启用，保持原有行为 |

`budget`（`system.host` / `doctor`）还会给出：`reasons`（命中原因）、`compat`（宿主是否存在 `proot` / `bwrap` / `qemu-x86_64` / `qemu-aarch64` 的只读探测）、`kvm`、`binder`、`cpu_count`、`memory_mb`。这些探测只用于展示与后续阶段（P1），P0 不会自动调用 `proot`。

配置（`~/.aisb/config.json` 或 `sandbox.create` 的 `config`）：

```json
{
  "budget": {
    "enabled": true,
    "only_small": true,
    "profile_override": null,
    "single_heavy": true,
    "nice": true,
    "nice_value": 10,
    "thread_cap": true,
    "thread_env": {
      "OMP_NUM_THREADS": "1",
      "OPENBLAS_NUM_THREADS": "1",
      "MKL_NUM_THREADS": "1",
      "NUMEXPR_NUM_THREADS": "1"
    },
    "wine_xvfb_screen": null
  }
}
```

- `profile_override`: `"small"` / `"standard"`，用于测试或强制策略；`null` 表示按实测自动判定。
- `only_small=false` 可让预算策略在 standard 主机也生效；`enabled=false` 完全关闭。
- 修改配置后，`system.host.budget.active` 会直接反映是否生效。

## 2. 重后端单实例锁

小主机启用预算时，以下 `(runtime, backend)` 同一时间只允许一个存活实例：

- `android/emulator`
- `android/qemu`
- `android/waydroid`
- `windows/qemu`

行为：

- 启动前在 `AISB_HOME/run/heavy.json` 写入持有者（`sandbox_id / runtime / backend / owner_pid / child_pid / started_at`），并用 `AISB_HOME/run/heavy.lock` 的 `flock` 串行化读写。
- 子进程启动后记录 `child_pid`。即使创建它的 CLI 进程已退出，只要 `child_pid` 仍存活，持有记录就保持有效，后续沙箱启动第二个重后端会收到：

```json
{
  "ok": false,
  "error": {
    "code": "E_BUSY",
    "message": "another heavy backend is already running: android/emulator (sandbox sb_xxx)",
    "hint": "Only one heavy backend (...) may run at a time on this small host. Stop sandbox sb_xxx first (sandbox.stop / sandbox.delete), or reuse the already running emulator/VM."
  }
}
```

- **陈旧锁自愈**：持有记录的 `child_pid` 不存在/已退出，或启动中的记录超过 120 秒宽限期且属主进程已退出，会被下一次申请原子替换，无需手工删文件。
- **释放**：`sandbox.stop`、`sandbox.delete`（经运行时 `cleanup`）会杀进程组并释放锁；启动失败（`Popen` 异常或子进程启动即退出）也会释放；`stop`/释放是幂等的，且只有持有者自己的 `sandbox_id` 能释放记录。
- **已有在线模拟器复用不冲突**：`android/emulator` 在拉起新进程前会先探测 `emulator-<port>` 是否已 `sys.boot_completed=1`；若已在线直接复用，不会申请新锁、也不会启动第二个 AVD。
- 边界：锁的作用域是**单个 `AISB_HOME`**，不是跨用户、跨主机或集群级分布式锁；直接手工运行 `emulator`/`qemu-system-x86_64` 不受 aisb 管理。`android/redroid`（Docker 容器）不在此列，建议用小主机时同样避免与上述重后端并发。

## 3. 沙箱子进程：线程上限与 nice

预算生效时：

- `linux/native`、`linux/rootfs`、`linux/docker`、`windows/wine` 的子进程环境默认注入 `budget.thread_env`（默认四个线程变量均为 `1`）。用户通过 `sandbox.exec` 的 `env` 或包内环境显式传入的同名变量**优先**；`budget.thread_cap=false` 可只关掉环境注入。
- `linux/native`、`linux/rootfs`、`linux/docker`、`android/emulator`、`android/qemu`、`windows/qemu` 的命令前缀 `nice -n <nice_value>`（默认 10），降低重负载对宿主交互的抢占；`budget.nice=false` 可关闭。
- `sandbox.exec` 的返回结构不变，因此现有客户端无需改动；可通过 `echo $OMP_NUM_THREADS` 与 `python3 -c 'import os; print(os.nice(0))'` 验证。

## 4. Android Emulator 小规格策略

- **guest 内存上限**：预算生效时上限为 `1024 MB`，并且不超过宿主有效内存的 25%（按 128 MB 向上取整、最低 512 MB）。自动值来自 `suggest_emulator_memory()`，再受此上限约束；例如 2 vCPU / 4 GB（有效 4032 MB）→ 自动 1024 MB（上限 1024 MB）；2 vCPU / 8 GB → 自动 2048 MB 被压到 1024 MB。
- **vCPU 上限**：预算生效时 `-cores` 不超过 2，自动值来自 `suggest_emulator_cores(effective_cpu_count(), guest_mem_mb)`。
- **启动参数**：`-no-window -no-audio -no-boot-anim -no-metrics -accel off|on -gpu swiftshader_indirect -memory <budget> -cores <budget> -netdelay none -netspeed full`；配置 `android.emulator_snapshot`（或沙箱 `config.snapshot`）时用 `-snapshot <name> -no-snapshot-save` 从命名快照恢复，否则 `-no-snapshot`；宿主 HTTP 代理运行时追加 `-http-proxy`。
- **观测**：`doctor` 的 `android.backends[emulator]` 现有字段不变，新增 `budget: {profile, active, capped_memory, capped_cores, nice}`；`memory_mb/cores` 返回的是预算后的实际取值。启动后沙箱 `config` 记录 `memory_mb / cores / emulator_budget`。
- **实测边界**：本仓库开发机（2 vCPU / 4 GB）**没有安装 Android SDK emulator / AVD**，因此 v0.4.0 只对参数构造、预算封顶、锁行为做了单元测试与纯函数验证，**未在本机实测模拟器启动耗时/内存曲线**；`suggest_emulator_cores` 在 2 vCPU 下返回 2，1 核 vs 2 核的 TCG 冷启动耗时对比属于待实测项（P1 再决定是否在 small profile 降到 1 核）。保留 `android.emulator_memory_mb / emulator_cores` 显式配置，但预算生效时仍会被上限约束并在 doctor 标出 `capped_*`。

## 5. Wine / Xvfb 调优

- **控制台程序不启 Xvfb**：`sandbox.exec`（`wine cmd /c`）、控制台 `pkg.launch`、静默 MSI 安装都不再包 `xvfb-run`；只有 GUI 程序（PE subsystem=Windows GUI）、EXE 安装器/卸载器和 `wineboot -i` 在需要时使用虚拟 X 显示。GUI 程序优先使用 `display.start` 管理的 Xvfb，失败时才回退 `xvfb-run`。
- **Xvfb 降规格**：small profile 下 `xvfb-run` 与 `DisplayManager` 默认屏幕为 `800x600x16`（standard 仍为 `1280x800x24`），`xvfb-run` 追加 `-nolisten tcp`。可用 `wine.xvfb_screen`（如 `"1024x768x16"`）或 `display.width/height/depth` / `display.start(width,height)` 显式覆盖；`wine.use_xvfb=false` 关闭 `xvfb-run` 包装（GUI 若已有 `DISPLAY` 仍可用）。
- **WINEPREFIX 轻量化环境**：`WINEDLLOVERRIDES=mscoree,mshtml=;winemenubuilder.exe=d;winedbg.exe=d`，禁用 Wine 菜单构建器（避免每个沙箱往宿主桌面菜单写项）与 Wine 调试器；其余（独立 `WINEPREFIX`、`WINEARCH=win64`、`WINEDEBUG=-all`、不设 `TMPDIR/TMP/TEMP`）保持不变。
- **实测边界**：本机未安装 Wine，Wine 调优的行参数/环境由 `tests/test_budget.py` 断言，真实 Wine 行为需在 CI（`ubuntu-24.04` + `wine64` + `xvfb`）中的控制台用例验证；`tests/test_wine_gui.py` 仍为 `AISB_TEST_WINE_GUI=1` 的 opt-in 用例，并已同步接受 small/standard 两种截图尺寸。

## 6. Windows QEMU

- 启动前申请重后端单实例锁（`E_BUSY` 规则同上），`sandbox.stop` / `sandbox.delete` 杀进程组并释放。
- small 主机上默认 `-m 4096 -smp 2` 会被预算压到 `-m ≤ 1024 -smp ≤ 2`，并加 `nice -n 10`；实际值写入沙箱 `config.memory_mb / cores / qemu_budget` 并在 `sandbox.start` 返回 `memory_mb / cores`。显式 `windows.qemu_memory_mb` 仍会被预算上限约束。
- 其他（`-snapshot`、RDP 端口转发、不自动安装包）不变；无 Windows qcow2 镜像的本机只用假 QEMU 脚本验证了启动/`E_BUSY`/停止释放链路，未验证真实 VM 启动。

## 7. 配置修复与边界

- 修复 `Config._load()` 对默认配置做浅拷贝导致 `Config.set()` 修改嵌套默认段（如 `budget`、`network`）污染进程内后续实例的问题，改为深拷贝隔离。
- 未实现（属于 P1/P2 或明确不做）：`proot` 自动回退、`qemu-user` 跨架构、快照预热/保存自动化、持久 shell、`system.metrics`、在宿主机物理层修改 GPU/PCI 固件；aisb 的预算策略只做**进程级限控与参数选型**，不创建 cgroup、不承诺硬性内存隔离；Wine 下“假装系统”的品牌/ABI 伪装不在本阶段。
