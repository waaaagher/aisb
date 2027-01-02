# 安全模型

`aisb` 的目标是**让 AI 可靠地运行外来安装包**，而不是做多租户强隔离的公有云沙箱平台。本文说明它实际提供了哪些边界、哪些不是边界，以及应该如何加固。

## 信任模型

- **操作者（你 / 你的 Agent）是受信任的**：调用 aisb 的人可以让它执行任意命令、安装任意包。aisb 不防御“恶意调用者”，它防御的是**失控的 AI**、**错误的参数**、**路径越界**和**损坏的数据**，并让所有行为可审计。
- **被运行的安装包/程序是不可信的**：它们可能做任何宿主用户能做的事，具体程度取决于后端（见下）。
- **AI 不可信但不恶意**：AI 可能幻觉、重复调用、写错路径；aisb 用 Schema 校验、路径约束、幂等、版本检查、快照与错误提示降低破坏面。

## 各后端的真实边界

| 后端 | 文件系统 | 进程/网络 | 是否安全边界 |
| --- | --- | --- | --- |
| `linux/native` | 命令以宿主用户身份运行，**能看到整个宿主文件系统**；`cwd` 与 `fs_*` 工具被限制在沙箱目录 | `unshare` pid/ipc/uts（默认加 net）；`isolate=false` 时不隔离；宿主禁止非特权 userns（如 Ubuntu 24.04 AppArmor 默认策略）时退回普通子进程并返回 `isolation: []`，此时 `network=false` 请求以 `E_BACKEND` 拒绝（fail-closed） | ❌ 只是便利与防误操作，不是安全隔离 |
| `linux/rootfs` | `chroot` 到 `<sandbox>/root`；`/workspace`、`/proc`、`/dev` 以 bind mount 挂入 | 需要 `CAP_SYS_ADMIN`（root）做 mount | ⚠️ 比 native 强，但 **root 可以逃出 chroot**；仅用于“隔离路径与依赖”，不防恶意 root 程序 |
| `linux/docker` | 容器内独立 rootfs | 取决于 Docker 配置 | ⚠️ 未在 CI 实测；未启用 `--network=none`、seccomp 定制等，按 Docker 默认隔离看待 |
| `windows/wine` | 私有 `WINEPREFIX`，但 Wine 的 `Z:\` 映射到宿主 `/`；程序以宿主用户运行 | 共享宿主网络与进程 | ❌ 不是安全边界 |
| `windows/qemu` | 完整虚拟机（硬件虚拟化） | 独立内核；user-mode NAT | ✅ 是最强边界，但 v0.1 未自动化安装，且需 KVM 才有实用性能 |
| `android/adb` | 共享的物理/虚拟设备 | 设备决定 | ❌ 多沙箱指向同一设备会共享应用与数据 |
| `android/waydroid` / `redroid` | 容器级隔离；redroid 用 `--privileged` | 容器网络（redroid 映射 `127.0.0.1:<port>`） | ⚠️ 适合单用户宿主；redroid 的 privileged 容器不是强隔离 |
| `android/qemu` | 完整虚拟机 | NAT + adb 端口转发 | ✅（性能受限） |
| `*/lite` | 不执行任何包代码，只读分析 + 暂存 | 无 | ✅ 只处理不受信文件解析（注意解析器健壮性） |

**结论**：不可信程序请放在 **QEMU 虚拟机**（Windows/Android）或你自己加固过的 Docker/云主机隔离里。`wine`/`native`/`rootfs` 适合运行可信来源的包、内部工具、测试样本与静态分析。

## aisb 实际实施的控制

### 1. 路径约束

- `sandbox.fs_*` 用 `safe_join(base, path)`：拒绝绝对路径、`..` 越界、以及解析后不在 `workspace/` 或 `home/` 内的路径；返回 `E_INVALID_INPUT`。
- `system.read_source` / `source_tree` 只允许白名单顶层目录（`aisb/ docs/ examples/ scripts/ tests/ skills/ docker/ .github/`）与根文件，拒绝 `..`、绝对路径与指向外部的符号链接。
- Wine 安装器选择 `entry` 后会校验 `entry` 解析后仍在 `WINEPREFIX` 内，否则 `E_INVALID_INPUT`（`package entry escapes the Wine prefix`）。
- 快照恢复（`tarfile`）逐成员检查：跳过绝对路径、含 `..`、指向暂存目录外的符号/硬链接、设备文件与 FIFO；只写普通文件。
- ZIP 解压（`_safe_unzip`）检查成员路径不越出目标目录。
- `policy.deny_paths`（默认 `/etc/shadow`、`/etc/gshadow`、`/root/.ssh`、`~/.aisb/config.json`）是保留的声明式敏感路径清单；当前版本 `sandbox.fs_*` 本身已只能访问 `workspace/` 与 `home/`，因此该清单**尚未在执行路径上强制拦截**，不要把它当作唯一防线。
- `sandbox.exec` 的 `env` 在 Linux 后端会忽略 `LD_PRELOAD`、`LD_LIBRARY_PATH` 及 `AISB_INNER`/`AISB_CWD` 等保留变量，键名必须是字母数字下划线；`network` 可按调用覆盖（仅 native/rootfs）。

### 2. 输入校验

- 每个工具都有 JSON Schema（类型、范围、枚举、`oneOf`、`required`），失败返回 `E_INVALID_INPUT` 与 `$` 路径定位。
- 安装包大小上限 `max_package_bytes`（默认 2 GiB）；HTTP 请求体上限 160 MiB（`http_server.MAX_BODY`）；输出截断 `max_output_bytes`（默认 256 KiB，head+tail），完整输出只落本地日志并通过 `output_ref` 引用。
- 超时：`default_timeout` 60s、`max_timeout` 1800s；子进程独立进程组，超时向整组发 SIGTERM/SIGKILL。
- 包名在落到文件系统前用 `[^A-Za-z0-9._-]+` 替换为 `_`，并去掉首尾的 `._`，避免路径注入。

### 3. 数据完整性

- Blob 以 SHA-256 寻址，`put` 写临时文件后 `os.replace` 原子落盘；读取/恢复时校验哈希。
- 快照带独立 SHA-256，恢复前比对（不匹配 `E_CHECKSUM`）。
- SQLite 使用 WAL；`rm` 类操作（卸载）只删除登记在 `meta` 中的路径且必须位于沙箱安装前缀下。

### 4. HTTP 服务

- 默认只监听 `127.0.0.1:8787`。
- 设置 `http_token` 或 `AISB_HTTP_TOKEN` 后，除 `GET /health` 外的全部端点要求 `Authorization: Bearer <token>`（常量时间比较）。
- 响应加 `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: SAMEORIGIN`；默认**不发送任何 CORS 头**（避免网页通过 DNS rebinding/CSRF 驱动本机未鉴权的服务），只有显式配置 `http_cors_origin` 才放行该来源。
- 错误只返回结构化消息，不自行暴露堆栈；`E_INTERNAL` 的提示引导 AI 去读源码。
- **没有 TLS、没有限流**：不要把端口直接暴露到公网；放在带 TLS 与鉴权的反向代理后，或只通过 SSH 隧道/本机回环访问。
- `/source/<path>`、`/ai/manifest` 会暴露源码与配置（token 已脱敏），未启用 token 时任何本机进程都可读。

### 5. 凭据与隐私

- `system.config` 与 `/ai/manifest` 对 `http_token` 等敏感字段做掩码；但 `config.json` 本身是明文存储的。
- `AISB_HOME` 下数据库、blob、沙箱文件与记忆**不加密**；需要时依赖磁盘加密（LUKS/云盘加密）与文件权限（建议 `chmod 700 ~/.aisb`）。
- 完整执行日志在 `AISB_HOME/logs/`，可能包含命令输出中的敏感信息；按需清理或限制目录权限。
- aisb 不主动联网上传任何数据；`pkg.install` 支持 URL 下载（由调用方触发），`redroid` 后端会 `docker pull`，`android/qemu` 不下载镜像。

### 6. 审计

所有工具调用、安装/升级/卸载/启动、快照、记忆写入都写 `events` 表（`events.tail`、`aisb events`、`GET /ai/events`）。事件只追加；没有任何工具提供删除事件的能力。

## 已知风险清单

1. **Wine / native / rootfs 不是安全边界**：运行恶意样本前请用 QEMU 虚拟机或独立的一次性 Linux 容器/主机。
2. **rootfs 后端需要 root 权限**并执行 `mount --bind`；它不会替你卸载挂载点以外的宿主路径，沙箱目录之外的操作仍以宿主 root 身份进行。
3. **Docker 后端**尚未在 CI 实测；`sandbox.stop` 只是停止容器，`sandbox.delete` 会尝试 `docker rm -f`，若失败可能留下容器。
4. **redroid 使用 `--privileged`**，容器内 root 对宿主内核接口有较大权限；仅限可信宿主。
5. **adb 设备共享**：同一设备上的不同沙箱会看到彼此的包；生产用每沙箱独立 redroid 端口或独立模拟器。
6. **依赖外部工具**（wine、adb、docker、qemu、xdotool、ImageMagick `import`、`xvfb-run`、`dpkg-deb`、`busybox`）：工具的漏洞与配置由宿主负责；aisb 只做参数拼接与输出解析，不负责沙箱化这些工具本身。
7. **不受信文件解析器**：APK/PE/DEB 解析器为纯 Python 手写，已做边界检查与异常兜底，但解析器健壮性不等同于成熟安全产品；不要对来源不明的文件开启自动执行。
8. **AI 误操作**：AI 可能误删包或覆盖沙箱文件。定期 `sandbox.snapshot_create` 可回滚；`policy.max_snapshots_per_sandbox` 默认保留 10 份。

## 加固清单（生产部署建议）

- [ ] 设置 `http_token`（强随机），仅监听 `127.0.0.1` 或内网地址，前置 TLS。
- [ ] `chmod 700 $AISB_HOME`；以专用低权限用户运行 `aisb`（这样 native/Wine 后端也不是 root）。
- [ ] 不可信安装包只在 `qemu` 后端（或外部隔离环境）执行；其它后端仅用于可信软件。
- [ ] 缩小 `policy.allowed_runtimes` / `allowed_package_formats` / `max_package_bytes` / `max_timeout`。
- [ ] 给 `AISB_HOME` 所在磁盘加密；定期备份数据库与快照。
- [ ] 不在不可信多租户宿主上启用 redroid 的 privileged 容器或 rootfs 后端。
- [ ] 监控 `events` 中 `package.install`、`sandbox.exec` 的异常来源与频率。
- [ ] 需要网络隔离时：`sandbox.create {runtime:"linux", network:false}`（native/rootfs），或在宿主防火墙层限制。

## 报告漏洞

请勿在公开 Issue 中披露未修复的安全问题。通过 GitHub Security Advisory 私下联系维护者，或发送邮件到仓库维护者地址（见 `pyproject.toml` 的 authors）。描述请包含：受影响的工具/后端、最小复现、影响范围与建议修复。我们会在确认后 7 天内回复，并在修复发布后致谢。
