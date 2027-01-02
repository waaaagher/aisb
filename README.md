# ai-native-app-sandbox (aisb) — AI 原生的多系统应用沙箱

> **在 Linux 云主机 / 云电脑里，为 AI 运行 Linux、Windows、Android、银河麒麟与纯血鸿蒙应用。**
> 每个能力都是一个带源码指针的 JSON 工具，AI 不需要任何前置知识就能完成安装、执行、截图、点击、卸载、回滚与记忆存取。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

`aisb`（AI Sandbox）是一个**零第三方依赖**（仅 Python 标准库 + SQLite）的沙箱运行时。它部署在一台 Linux 主机上，向下调用命名空间 / chroot / Docker / Wine / adb / Android Emulator / waydroid / QEMU / hdc，向上只暴露一套自描述接口（MCP stdio、HTTP JSON、CLI 三种入口）和一份**完整公开的源码**。

```
                AI Agent (Claude / GPT / 任意支持 MCP 或 HTTP 的模型)
                                    │
        ┌───────────────────────────┼────────────────────────────┐
        │  MCP stdio (`aisb mcp`)   │  HTTP JSON (`aisb serve`)  │  CLI (`aisb ...`)
        └───────────────────────────┼────────────────────────────┘
                                    ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                         aisb  (单个 Python 包)                            │
│                                                                          │
│  system.*  自描述 / 源码读取 / doctor          events.tail  审计日志       │
│  sandbox.* 创建 / 执行 / 文件系统 / 快照       display.*     Xvfb+截图+输入 │
│  pkg.*     安装 / 升级 / 回滚 / 卸载 / 启动     android.*    截图 / 输入    │
│  memory.*  写入 / 混合检索 / 上下文预算 / 导出   net.*  宿主代理 / 抓取 / 端点提示 │
├──────────────────────────────────────────────────────────────────────────┤
│ runtime 层   linux        windows          android            kylin (银河麒麟)  harmony (纯血鸿蒙) │
│  backend   native/rootfs  wine / qemu /    adb / emulator /   rootfs / native / hdc / lite         │
│            /docker        lite             waydroid / redroid lite                                │
│                                            / qemu / lite                                         │
├──────────────────────────────────────────────────────────────────────────┤
│ storage 层   SQLite(WAL + FTS5 trigram) │ SHA-256 CAS blob │ tar.gz 快照   │
└──────────────────────────────────────────────────────────────────────────┘
```

## 能力矩阵（诚实版）

下表的“本机已验证”指在仓库自带的 `tests/` 中真实跑通，而不是纸面设计。

| 运行时 | 后端 | 实际执行能力 | 本机已验证 |
| --- | --- | --- | --- |
| **Linux** | `native` | 非特权命名空间（pid/ipc/uts/net）内执行命令，工作区绑定 | ✅ 命名空间执行、PID=1、超时杀进程组、网络开关、路径穿越拒绝 |
| Linux | `rootfs` | chroot 进每沙箱独立 rootfs（busybox/Alpine/Debian），包安装到 chroot 内 | ✅ 真 chroot 执行 + DEB/tar.gz 安装、启动、升级、卸载 |
| Linux | `docker` | 每沙箱持久容器，`docker exec/cp` | ⚠️ 代码路径存在，本机无可用镜像未实测 |
| **Windows** | `wine` | 每沙箱私有 WINEPREFIX，静默安装 EXE/MSI/ZIP/BAT，控制台程序同步取输出且不启 Xvfb，GUI 程序自动起按主机预算定规格的 Xvfb 后分离运行 | ✅ 控制台 EXE、GUI MessageBox、截图、坐标点击关闭 |
| Windows | `qemu` | 完整 Windows 虚拟机（qcow2、快照模式、端口转发）生命周期骨架 | ⚠️ 仅生命周期骨架，需自备 Windows 镜像 |
| Windows | `lite` | 暂存 + PE 静态分析（架构、GUI/控制台、安装器类型） | ✅ |
| **Android** | `adb` | 通过 adb 向真机/模拟器安装 APK、启动、截图、输入、exec | ⚠️ 需安装 platform-tools 并连接设备（单元测试用 fake adb 覆盖命令链路） |
| Android | `emulator` | 按需拉起 Android Emulator AVD（**无 KVM 时走 TCG 软件模拟**，guest 内存按宿主自动取值并在 small 主机封顶 1024 MB / ≤2 vCPU，可复用已在线模拟器，`android.emulator_snapshot` 可从命名快照恢复），再经 adb 安装/启动/截图/输入；`sandbox.stop` 收进程 | ✅ 端到端流程（`pkg.install → launch → screenshot`）经用户在自备环境测试通过（2027-01-02）；开发机为 4 GB 无 KVM 容器，可复现边界为冷启动到 `boot_completed=1` 已实测、安装阶段受 4 GB 宿主内存限制（已加自动内存 1024 MB 与模拟器复用优化） |
| Android | `waydroid` | Waydroid 容器会话（需 binder/ashmem 内核支持） | ⚠️ 需宿主机支持 |
| Android | `redroid` | Docker + binderfs 的无人值守 Android 容器（adb over TCP） | ⚠️ 需 Docker 守护进程、binderfs、本地镜像 |
| Android | `qemu` | Android-x86 / Bliss OS 镜像 + adb 端口转发（每轮重连 adb，`qemu_bin`/`accel`/`boot_timeout` 可配） | ⚠️ 需自备镜像，无 KVM 时很慢；云主机上推荐用上面的 `emulator` |
| Android | `lite` | 暂存 + 纯 Python 解析 APK（AXML、ARSC 资源标签解析、权限、ABI、DEX 数、启动 Activity） | ✅ 完整安装/升级/回滚/卸载/检查 |
| **银河麒麟** | `rootfs` | chroot 进麒麟/openKylin rootfs（`/etc/os-release` 识别写入 `rootfs_os`），RPM 纯 Python 解包进 rootfs | ⚠️ 需自备麒麟 rootfs 与 root/用户命名空间（本机以 rootfs 夹具测过安装/卸载；chroot 执行在 root 环境测试跳过） |
| 银河麒麟 | `native` | 麒麟构建的 ELF / RPM 载荷解到 `<sandbox>/root` 后在宿主 Linux 用户态执行 | ✅ 合成 RPM（gzip/cpio）真实解包、加可执行位、`pkg.launch` 执行并取 stdout、卸载清理 |
| 银河麒麟 | `lite` | 暂存 + RPM/DEB/ELF 静态分析（纯 Python 读 RPM header + cpio，支持 gzip/xz/zstd，拒绝路径穿越） | ✅ |
| **纯血鸿蒙** | `hdc` | 通过 `hdc` 向 HarmonyOS NEXT 真机/DevEco 模拟器安装 HAP、`aa start` 启动、`bm uninstall`、`snapshot_display` 截图、`uitest uiInput` 输入、`shell` | ⚠️ 代码路径 + fake hdc 命令链测试；无公开 x86 模拟器，真实执行需接鸿蒙设备 |
| 纯血鸿蒙 | `lite` | 暂存 + 纯 Python 解析 HAP（`module.json`/`pack.info`：bundleName、版本、API、abilities、permissions、ABIs、`$string:` 应用名、图标提取） | ✅ |

> **一句话选型**：任何 Linux 机器上开箱即用 `linux/native`、`linux/rootfs`、`windows/wine`、`kylin/native`、`android/lite`、`harmony/lite`、`windows/lite`；想要真实 Android 执行，**没有 KVM 的云主机用 `android/emulator`**（`scripts/setup_android_host.sh` 一条命令装好 emulator + 镜像 + AVD），有 binder 的宿主用 `waydroid` / `redroid`，有设备用 `adb`；麒麟二进制/RPM 用 `kylin/native`（宿主 glibc 兼容）或 `kylin/rootfs`；纯血鸿蒙 HAP 需要一台能被 `hdc list targets` 看到的鸿蒙设备（否则只能 `lite` 分析）。`aisb doctor` 会逐后端告诉你为什么不可用、该装什么。
>
> **2 vCPU / 4 GB 小主机**：v0.4.0 起 `system.host` / `doctor` 会给出 `small` profile 与预算策略——重后端（Android Emulator / Android QEMU / Waydroid / Windows QEMU）同一时间只允许一个存活实例（冲突返回 `E_BUSY`），沙箱命令自动带线程上限与 `nice`，Wine 控制台不启 Xvfb、GUI 用 `800x600x16`，模拟器 guest 内存封顶 1024 MB、vCPU ≤2。详见 [`docs/RESOURCE_BUDGET.md`](docs/RESOURCE_BUDGET.md)。

## 快速开始

```bash
git clone https://github.com/waaaagher/ai-native-app-sandbox.git
cd aisb
python3 -m pip install -e .        # 仅需 Python >= 3.10，无第三方依赖

aisb doctor                         # 探测本机所有后端，输出可用性与安装提示
aisb demo                           # 端到端演示：Linux exec / 包生命周期 / 快照 / APK 分析 / Wine / 记忆

# 1) 创建沙箱并执行命令
SID=$(aisb sb create --runtime linux | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["id"])')
aisb exec "$SID" -c 'uname -a; echo hello from aisb'

# 2) 粘贴安装包（base64 直接给 AI，或给路径 / URL）
aisb pkg install-b64 "$SID" "$(base64 -w0 ./app.deb)"
aisb pkg launch "$SID" app -- --version

# 3) Windows 控制台程序
WID=$(aisb sb create --runtime windows | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["id"])')
aisb pkg install "$WID" ./examples/hello-windows.exe
aisb pkg launch "$WID" hello-windows -- --name world

# 4) 以 MCP 或 HTTP 暴露给任意 AI
aisb mcp                            # MCP stdio（Claude Desktop / 任意 MCP 客户端）
aisb serve --port 8787              # HTTP JSON + OpenAPI + 浏览器概览页
```

完整演示脚本见 [`scripts/smoke.sh`](scripts/smoke.sh)；无 KVM 云主机想跑真实 Android 应用，先执行 [`scripts/setup_android_host.sh`](scripts/setup_android_host.sh) 再 `aisb sb create --runtime android`（自动选中 `emulator` 后端）。

### 接入 AI 客户端

**MCP（stdio）** —— 把下面这段放进支持 MCP 的客户端配置：

```json
{
  "mcpServers": {
    "aisb": {
      "command": "aisb",
      "args": ["mcp"],
      "env": { "AISB_HOME": "/root/.aisb" }
    }
  }
}
```

MCP 服务器提供：64 个工具、资源（`aisb://manifest`、`aisb://source/tree`、`aisb://readme`、`aisb://prompts/quickstart`）与资源模板（`aisb://source/{path}`），以及两个提示词（`aisb-quickstart`、`aisb-install-pasted-package`）。协议版本兼容 `2025-06-18` / `2025-03-26` / `2024-11-05`。

**HTTP JSON**：

```bash
aisb serve --host 127.0.0.1 --port 8787            # 或 AISB_HTTP_TOKEN=secret aisb serve
curl -s localhost:8787/health
curl -s localhost:8787/ai/manifest | jq .data.tools | length
curl -s -X POST localhost:8787/ai/call -H 'content-type: application/json' \
     -d '{"tool":"sandbox.create","arguments":{"runtime":"linux"}}'
```

- `GET /health` · `GET /docs`（浏览器概览）· `GET /ai/manifest` · `GET /ai/tools` · `GET /openapi.json`
- `GET /source/tree` · `GET /source/<path>?start=1&end=200` · `GET /ai/events`
- `POST /ai/call`（别名 `/tools/call`、`/v1/call`），Body 为 `{"tool": "...", "arguments": {...}}` 或 `{"name": "...", "arguments": {...}}`
- 配置了 `http_token` 或 `AISB_HTTP_TOKEN` 后，除 `/health` 外都需要 `Authorization: Bearer <token>`

## 为什么说它是“AI 原生”

1. **工具即源码，源码即工具。** 每个工具的返回里带 `source` 指针（文件 + 行号），`system.source_tree` / `system.read_source` / HTTP `/source/<path>` / MCP 资源 `aisb://source/{path}` 可以读到仓库里**任何**实现文件。AI 不需要猜行为，直接读代码。
2. **统一信封。** 任何入口、任何工具都返回同一结构：

   ```json
   { "ok": true, "tool": "pkg.launch", "data": { }, "duration_ms": 132 }
   { "ok": false, "tool": "pkg.launch", "error": {
       "code": "E_NOT_FOUND", "message": "...", "hint": "Call pkg.list ...",
       "retryable": false, "details": { } }, "duration_ms": 3 }
   ```

   错误码稳定：`E_INVALID_INPUT`、`E_NOT_FOUND`、`E_CONFLICT`、`E_POLICY_DENIED`、`E_RUNTIME_UNAVAILABLE`、`E_TIMEOUT`、`E_LIMIT`、`E_VERSION`、`E_BACKEND`、`E_CHECKSUM`、`E_AISB`、`E_INTERNAL`；每条都带可执行的 `hint`。
3. **一次调用完成一件事。** `sandbox.exec_batch`、`sandbox.fs_write_many`、`pkg.install_b64`、`memory.context` 把多步操作压缩成一次往返，减少 token 消耗。
4. **自描述。** `system.manifest` 一份 JSON 就包含：入口点、后端能力矩阵、全部工具 JSON Schema、推荐工作流、限制、源码地图。`system.tools?full=true` 可只取工具表。
5. **完全可审计。** 所有工具调用、安装、执行、记忆写入都写入 SQLite `events` 表，`events.tail` / `aisb events` / `GET /ai/events` 可查。

## 安装包生命周期

支持格式：`deb`、`rpm`、`elf`、`appimage`、`tar.gz`、`tar.xz`、`zip`、`sh`、`apk`、`hap`、`exe`、`msi`、`bat`、`cmd`（`policy.allowed_package_formats` 可改；`rpm`/`hap` 的解析器都是纯 Python，不依赖 `rpm`/`hdc` 工具）。

```text
ingest ──► blob (SHA-256 CAS) ──► analyze ──► install ──► launch
  │  path / URL / data: URI / base64 / data_b64         │
  │                                                     ├── upgrade  (保留上一版本)
  │                                                     ├── rollback (可反复切换)
  │                                                     └── uninstall
```

- **幂等**：同包同版本同内容重复安装不会重复落盘；同版本不同内容会报 `E_CONFLICT`；降级用 `pkg.upgrade` 会被 `E_VERSION` 拒绝（除非明确走 rollback）。
- **自动回滚**：升级过程中任何一步失败，自动恢复到升级前的包记录与文件。
- **直接粘贴**：`pkg.install_b64` 接受用户贴给 AI 的整段 base64（容忍换行、空白、`data:` URI、URL-safe 字符）。大包建议走 URL 或让 AI 分片写入文件再 `pkg.install` 路径。
- **入口自动识别**：tar.gz 查 `bin/`、`usr/bin/`、可执行位；DEB 读 `control` 的 `Package/Version/Architecture/Depends` 与 `data.tar.*`；RPM 读 header tags 与 cpio payload；EXE 区分控制台/GUI 与 Inno/NSIS 安装器；APK 解析 `AndroidManifest.xml` 与 `resources.arsc`；HAP 解析 `module.json`/`pack.info` 与 `$string:` 应用名、图标。

## AI 记忆库

`memory.*` 是内置的长期记忆，与沙箱数据同库（SQLite WAL）但完全独立：

- **写入**：`memory.put` 支持 `key` upsert、内容去重、`tags`、`kind`、`importance`、`ttl_seconds`、`namespace`。
- **检索**：`memory.search` 三路融合——SQLite **FTS5 trigram**（对中文子串友好）+ 短查询回退 `LIKE` + 本地 **hashing embedder** 向量召回，RRF 融合排序，返回 `matched_by: ["fts","vector"]`。
- **省 token**：`memory.context(query, budget_tokens)` 按预算把最相关的记忆拼成一段可直接塞进提示词的文本。
- **整理**：`memory.forget`、`memory.link` / `memory.related`（记忆间有向关系）、`memory.consolidate`（清理过期、去重、优化 FTS）。
- **可迁移**：`memory.export` / `memory.import`（JSON 或 JSONL，向量不落盘，导入时重建）。
- **可追溯**：`memory.journal` 给出记忆事件时间线。

## 图形界面（无头 GUI）

GUI 程序不需要真实显示器：`DisplayManager` 为每个沙箱起一个私有 **Xvfb**（默认 1280×800×24）。

```
display.start ──► display.status ──► display.windows   (xwininfo 列窗口标题/几何)
                       │
                       ├── display.screenshot  ──► PNG（同时作为 MCP image content 返回）
                       ├── display.click / move / type / key / scroll   (xdotool)
                       └── android.screenshot / android.input           (adb)
```

Wine GUI 程序（例如 `examples/hello-windows-gui.exe`）在 `pkg.launch` 时默认**分离运行**，AI 随后可截图查看并点击“确定”关闭；控制台程序默认同步等待并返回 stdout/stderr/exit_code。

## 沙箱与隔离

- **文件边界**：`sandbox.fs_*` 只允许访问沙箱的 `workspace/` 与 `home/`，路径穿越、绝对路径越界、符号链接逃逸都会被拒绝；`policy.deny_paths` 是保留的声明式敏感路径清单（当前未在执行路径强制拦截，见 SECURITY.md）。
- **进程边界**：Linux `native` 使用 `unshare(CLONE_NEWPID|NEWIPC|NEWUTS|可开关 NEWNET)`，命令以 `setsid` 启动，超时后杀整个进程组；输出超限按 head+tail 截断，完整日志写入 `AISB_HOME/logs`。宿主禁止非特权用户命名空间时退回普通子进程并在 `doctor` 中标注 `isolation: []`，此时 `network=false` 返回 `E_BACKEND`（fail-closed，不静默放行）。
- **策略**：`policy.allowed_runtimes`、`policy.allowed_package_formats`、`max_package_bytes`、`max_timeout`、`max_snapshots_per_sandbox`；`isolate=false` 可关闭命名空间（仅调试用）。
- **快照**：`sandbox.snapshot_create` 打包沙箱目录（workspace/home/安装产物/Wine prefix）与包表为 tar.gz（带 `__aisb_snapshot__.json`，可选 `include_memory` 连记忆一起存），`restore` 校验哈希后原子回滚并清理会话与显示状态。
- **Docker**：不是安全边界，默认只监听 `127.0.0.1`；生产请加 `http_token` 并放在反向代理后。详见 [`docs/SECURITY.md`](docs/SECURITY.md)。

## 目录与数据布局

```
AISB_HOME (默认 ~/.aisb)
├── config.json          # 配置（AISB_HOME 下，可整体拷贝迁移）
├── aisb.db              # SQLite: sandboxes/sessions/packages/files/snapshots/events/memories/kv
├── blobs/ sha256/…      # 内容寻址的安装包与文件
├── sandboxes/<id>/      # 每沙箱 rootfs、workspace、home、Wine prefix
├── snapshots/           # tar.gz 快照
├── logs/                # 完整执行日志
└── run/                 # 运行期状态（Xvfb 显示号、PID）
```

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 分层架构、数据流、数据库 Schema、工具注册机制、快照格式 |
| [`docs/AI_PROTOCOL.md`](docs/AI_PROTOCOL.md) | 统一信封、MCP/HTTP/CLI 入口、错误码、推荐工作流、提示词 |
| [`docs/ANDROID.md`](docs/ANDROID.md) | adb / **emulator（无 KVM 的 TCG 方案，含 `setup_android_host.sh`）** / waydroid / redroid / QEMU / lite 各后端的宿主前置与排障 |
| [`docs/KYLIN.md`](docs/KYLIN.md) | 银河麒麟 / openKylin：rootfs / native / lite 后端、纯 Python RPM 解析与解包、能力边界 |
| [`docs/HARMONY.md`](docs/HARMONY.md) | 纯血鸿蒙 HarmonyOS NEXT：hdc 后端（真机/DevEco 模拟器）、lite HAP 分析、为什么没有 x86 模拟器 |
| [`docs/WINDOWS.md`](docs/WINDOWS.md) | Wine 前缀、安装器、GUI 自动化、QEMU 虚拟机、常见问题 |
| [`docs/MEMORY.md`](docs/MEMORY.md) | 记忆模型、混合检索原理、预算、导出格式、调优 |
| [`docs/NETWORKING.md`](docs/NETWORKING.md) | 联网组件（本地 HTTP/CONNECT 代理、`net.fetch`、各运行时访问宿主的端点）与 cgroup 感知的 Linux 云主机适配 |
| [`docs/RESOURCE_BUDGET.md`](docs/RESOURCE_BUDGET.md) | 主机分级（small/standard）、重后端单实例锁（`E_BUSY`）、线程上限/nice、Android Emulator 与 Wine/Xvfb 调优及实测边界 |
| [`docs/SECURITY.md`](docs/SECURITY.md) | 信任模型、边界、已知风险与加固清单 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 开发、测试、提交规范、新增后端的步骤 |
| [`skills/aisb/SKILL.md`](skills/aisb/SKILL.md) | 给 Agent 的即用技能说明（可直接放进 skills 目录） |

## 配置速查

```bash
aisb init                                      # 创建 AISB_HOME 并打印路径
export AISB_HOME=/data/aisb                    # 自定义数据目录
aisb doctor --json                             # （默认就是 JSON）逐后端能力探测
cat ~/.aisb/config.json                        # 首次 init 后生成，可手改
```

常改项：`http_token`、`isolate`、`windows.wine.binary`、`android.redroid_image`、`android.avd_image`、`android.emulator_avd`、`android.emulator_avd_home`、`android.emulator_memory_mb`（auto/1024/1536/2048）、`android.emulator_snapshot`、`android.boot_timeout`、`harmony.hdc`、`kylin.rootfs`、`windows.qcow2`、`policy.*`。`system.config` 返回脱敏后的生效配置。

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `AISB_HOME` | 数据目录，默认 `~/.aisb` |
| `AISB_HTTP_TOKEN` | 覆盖 `http_token`，用于 HTTP Bearer 鉴权 |
| `AISB_HTTP_HOST` / `AISB_HTTP_PORT` | 覆盖 HTTP 监听地址 / 端口 |

## 已知限制（请先读）

- **Linux 命名空间隔离受宿主限制时**：若宿主禁止非特权用户命名空间（Ubuntu 24.04 默认 AppArmor 策略即是），`linux/native` 退回普通子进程并在 `doctor` 中标注 `isolation: []`；显式 `network=false` 会返回 `E_BACKEND` 而不会静默放行。需要隔离请 root 执行 `sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` 或使用 `rootfs`/`docker`。
- **Android 真实执行**：`emulator` 后端已在无 KVM / 无 binder / 无 Docker / 无 root 的云主机上实测到冷启动完成（`sys.boot_completed=1`），完整 `pkg.install → launch → screenshot` 流程经用户在自备环境实测通过（2027-01-02，见能力矩阵与 CHANGELOG v0.2.0）；4 GB 内存宿主请依赖自动 guest 内存（1024 MB）或显式 `android.emulator_memory_mb=1024` 避免宿主 OOM；`adb`/`waydroid`/`redroid`/`qemu` 在本机无设备/无 binder/无 Docker 镜像/无 Android-x86 镜像（SourceForge 下载被 Cloudflare 拦截），只做了代码路径与 fake 命令链测试，未在 CI 中实测。TCG 冷启动约 6–10 分钟、单实例约 2 GB 内存，不适合高并发。
- **银河麒麟**：`kylin` 是用户态运行时（继承 `linux` 的命名空间/chroot），不含麒麟内核补丁、KYSEC 与 UKUI 桌面；`rootfs` 后端需自备麒麟 rootfs 与 root/用户命名空间，仓库只在 root 环境做 chroot 执行测试；RPM 解包不跑 `%post`、不写 RPM 数据库、不做依赖求解。
- **纯血鸿蒙**：HarmonyOS NEXT 没有公开的 x86 容器/模拟器，`harmony` 在无鸿蒙设备时只能 `lite`（暂存 + HAP 分析）并明确返回 `runnable=false`；`hdc` 后端只在本机用 fake `hdc` 验证了命令链与返回解析。
- **Windows QEMU 后端**目前只有虚拟机生命周期骨架，不包含自动化安装 Windows 或桌面交互；需要真实 Windows 应用请优先用 `wine`。
- **Docker 后端**未在本机实测（daemon 存在但无法拉取镜像）。
- 本地 hashing embedder 是**零依赖的语义近似**，不是神经网络嵌入；跨语言/强同义查询召回弱于真实 embedding 模型，但中文子串、关键词、短查询场景可靠。
- Wine 兼容性受 Wine 版本限制，Denuvo / 内核级反作弊 / 需要真实 GPU 驱动的程序可能无法运行。
- `AISB_HOME` 下数据默认不加密，敏感记忆请依赖主机磁盘加密与访问控制。

## 开源协议

[MIT](LICENSE) — 可自由使用、修改、商用，请保留版权与许可声明。

## English overview

`aisb` is an AI-native sandbox that runs **Linux, Windows, Android, Kylin (银河麒麟) and HarmonyOS NEXT (纯血鸿蒙) apps inside a Linux cloud host** (Android works on KVM-less hosts through the on-demand Android Emulator backend in TCG mode). It exposes every capability as a self-describing JSON tool with source pointers (MCP stdio, HTTP JSON, CLI, full source readable by the agent), handles package lifecycle (`install → launch → upgrade → rollback → uninstall`) for APK/EXE/MSI/DEB/AppImage/tar.gz/zip/base64-pasted payloads, drives headless GUIs via Xvfb + screenshots + synthetic input, and ships a built-in AI memory store (SQLite FTS5 trigram + hashing-vector hybrid retrieval with token budgets and export/import). Zero third-party Python dependencies. MIT licensed.
