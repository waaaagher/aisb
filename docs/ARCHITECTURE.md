# 架构（Architecture）

`aisb` 的定位是：**宿主是 Linux（云主机 / 云电脑 / 容器），为 AI 提供 Linux、Windows、Android 三类隔离运行环境，并把全部能力与全部源码暴露给 AI。**

本文说明代码分层、一次调用的数据流、存储模型、快照格式和扩展点。所有路径相对仓库根目录，AI 可用 `system.read_source` 直接核对。

## 1. 分层

```
aisb/
├── core/            基础设施
│   ├── errors.py    AisbError 及子类（映射到稳定错误码）
│   ├── util.py      id / sha256 / 版本比较 / safe_join / base64 解码 / 原子写
│   ├── config.py    AISB_HOME 布局 + config.json（深合并默认配置）
│   ├── db.py        SQLite（WAL）+ Schema + FTS5 触发器
│   └── events.py    审计事件 emit / tail
├── packages/        安装包
│   ├── analyzers/
│   │   ├── apk.py         AXML + ARSC 纯 Python 解析
│   │   ├── axml.py        AXML 二进制 → XmlElement
│   │   ├── axml_writer.py 测试夹具用的 AXML 构造器
│   │   ├── pe.py          PE/COFF：架构、GUI/控制台、DLL、.NET、安装器特征
│   │   ├── deb.py         ar + tar(.gz/.xz/.zst)，control/data 字段
│   │   └── __init__.py    sniff_format / analyze_package
│   ├── store.py     BlobStore：SHA-256 内容寻址
│   └── manager.py   PackageManager：ingest/install/upgrade/rollback/uninstall/launch
├── runtimes/        执行后端
│   ├── base.py      Runtime 接口
│   ├── proc.py      run_process：setsid、RLIMIT、超时杀进程组、head/tail 截断
│   ├── linux.py     native / rootfs / docker
│   ├── windows.py   wine / qemu / lite
│   ├── android.py   adb / emulator / waydroid / redroid / qemu / lite
│   ├── kylin.py     rootfs / native / lite（银河麒麟 / openKylin，继承 LinuxRuntime）
│   ├── harmony.py   hdc / lite（纯血鸿蒙 HarmonyOS NEXT）
│   ├── display.py   Xvfb + import + xdotool + xwininfo
│   └── __init__.py  get_runtime / all_runtimes
├── sandbox/
│   └── manager.py   SandboxManager：生命周期、exec、fs_*、snapshot_*
├── memory/          AI 记忆库
│   ├── embeddings.py  HashingEmbedder（字符 n-gram + 词 + 数字/标识符片段，256 维）
│   └── store.py       MemoryStore：put/search/context/forget/link/export/import…
├── api/             对 AI 的接口
│   ├── tools.py       59 个工具 + Schema 校验 + 统一信封
│   ├── manifest.py    清单 / 源码树 / 源码读取 / 源码摘要（AST）
│   ├── mcp_server.py  MCP stdio（JSON-RPC 2.0，tools/resources/prompts）
│   ├── http_server.py HTTP JSON + OpenAPI + 浏览器概览页
│   └── __init__.py
├── app.py           AppContext 组装 + doctor()
├── cli.py           命令行（与工具表一一对应）
├── demo.py          aisb demo 端到端演示
└── __main__.py      python -m aisb
```

### AppContext

`aisb/app.py` 的 `AppContext` 是所有状态的所有者，工具处理器只依赖它：

| 属性 | 作用 |
| --- | --- |
| `config` | 配置对象（`AISB_HOME`、`config.json`） |
| `db` | SQLite 连接工厂（线程本地短连接） |
| `events` | 事件写入与查询 |
| `blobs` | SHA-256 CAS |
| `sandboxes` | `SandboxManager` |
| `packages` | `PackageManager` |
| `memory` | `MemoryStore` |
| `display` | `DisplayManager` |
| `runtimes` | 运行时注册表（`get_runtime(name)`） |

## 2. 工具注册与一次调用的数据流

`aisb/api/tools.py` 用装饰器声明工具：

```python
@tool("sandbox.exec",
      title="Execute command", group="sandbox", mutating=True,
      description="Run a command inside a sandbox …",
      schema=obj({"sandbox_id": SANDBOX_ID, "cmd": {"type": "string"}, …}, required=["sandbox_id", "cmd"]))
def _sandbox_exec(ctx, a):
    return ctx.sandboxes.exec(...)
```

装饰器同时记录**声明它的源码文件与行号**，`system.manifest` / `system.tools` 会带上 `source: {file, line}`，AI 可立即 `system.read_source`。

一次调用（以 HTTP 为例）：

```
POST /ai/call {"tool":"pkg.install","arguments":{...}}
        │
        ▼
call_tool(ctx, name, args, mcp=False)
  1. 查 TOOLS[name]                       → 未知工具 E_NOT_FOUND（附可用工具建议）
  2. validate(args, schema)               → 类型/范围/枚举/oneOf/required → E_INVALID_INPUT
  3. handler(ctx, args)                   → 业务逻辑
  4. 业务层异常 AisbError                  → {code,message,hint,retryable,details}
     未预期异常                            → E_INTERNAL（附源码指针提示）
  5. emit 审计事件                         → events 表
  6. 包装统一信封 {ok,tool,data|error,duration_ms}
```

MCP 模式下第 6 步改为返回 MCP `content` 数组；图像工具（`display.screenshot` 等）的 `_mcp_content` 会作为 `type:"image"` 内容返回，同时 JSON 里仍带 `path/rel_path/sha256`。

三个入口共用同一个 `call_tool`：

- **MCP stdio**：`aisb mcp` → `mcp_server.serve_stdio()`，按行读写 JSON-RPC，支持 `initialize`、`notifications/*`、`tools/list`、`tools/call`、`resources/list`、`resources/read`、`prompts/list`、`prompts/get`、`ping`。
- **HTTP**：`aisb serve` → `http_server.make_server()`，标准库 `ThreadingHTTPServer`。
- **CLI**：`aisb <group> <verb>` → 拼参数后调用同名工具，默认输出格式化 JSON（`--compact` 输出单行）。

## 3. 运行时模型

运行时接口（`runtimes/base.py`）约定：`backends(ctx)` 能力探测、`install/launch/uninstall/exec` 以及可选的 `start/stop/screenshot/input`。`SandboxManager` 负责把沙箱记录、目录、display、快照串起来。

### 沙箱目录

```
AISB_HOME/sandboxes/<sandbox_id>/
├── workspace/     # 默认 cwd，fs_* 的可见区；rootfs 后端把它 bind 到 chroot 的 /workspace
├── home/          # 每沙箱 HOME
├── root/          # native/docker/lite 的安装产物（opt/aisb/<pkg>…）
├── rootfs/        # 默认 rootfs 位置；rootfs 后端实际用 config.rootfs（可由 --rootfs 指定外部目录）
├── wineprefix/    # Wine WINEPREFIX（仅 windows/wine）
├── blobs_stage/   # lite 后端暂存的原始安装包
├── cache/ config/ data/   # Wine 的 XDG_*_HOME 重定向
└── tmp/
```

`linux/rootfs` 的包安装与 `docker` 的容器文件系统都由各自后端管理；快照只打包 `<sandbox_id>/` 目录，所以用 `--rootfs` 指向外部目录时，rootfs 内容不在快照内（快照会保存 `config.rootfs` 路径与包表）。

`fs_write/read/list/stat/delete` 通过 `safe_join` 限制在 `workspace/` 与 `home/` 之内；软链接逃逸、`..`、绝对路径越界都会被拒绝并返回 `E_INVALID_INPUT`。

### 后端要点

| 后端 | 实现要点 |
| --- | --- |
| `linux/native` | `unshare` 进入 pid/ipc/uts（`isolate.network=false` 时保留网络；否则加 net），`chroot` 不用；cwd 为 workspace；环境取 `default_env`。依赖 `unshare` 可执行文件与内核允许非特权用户命名空间；若被宿主策略（如 Ubuntu 24.04 AppArmor）禁止，`doctor` 返回 `isolation: []` 并附 hint，`network=false` 返回 `E_BACKEND`（不静默降级）。 |
| `linux/rootfs` | `chroot <sb>/root <cmd>`；启动前 bind mount `/workspace`→`/workspace`、`/proc`→proc、tmpfs `/dev` 并补齐 `/dev/null|zero|random|urandom|tty`；包安装路径映射到 chroot 内（`_install_root`）。需要 CAP_SYS_ADMIN（root）做 mount。 |
| `linux/docker` | 每沙箱一个持久容器（名字含 sandbox id），`docker exec` 执行、`docker cp` 投递文件；安装 deb 时 `dpkg -i`。**实验性**：需要可拉取镜像的 Docker 守护进程。 |
| `windows/wine` | 私有 `WINEPREFIX=<sandbox>/wineprefix`，`WINEDEBUG=-all`；安装器：Inno/NSIS EXE、MSI（`msiexec /i`）、ZIP 解压、BAT/CMD；`pkg.launch` 对 GUI 程序默认 detached（在 `xvfb-run` 包裹下启动），控制台程序同步等待并过滤 Wine 的 `X connection to :NN broken` 噪声。 |
| `windows/qemu` | 生命周期骨架（start/stop），`windows.qcow2` 指定镜像；未实现自动安装与桌面交互。 |
| `windows/lite` | 只做暂存 + PE 静态分析。 |
| `android/adb` | `adb install -r`、`am start`、`monkey`/`input`、`screencap`、`adb shell`。 |
| `android/emulator` | 自动拉起 Android Emulator AVD（无 KVM 时 `ANDROID_I_WANT_MY_TCG=yes` + `-accel off` 走 TCG，`-no-window -no-snapshot -gpu swiftshader_indirect`），`adb start-server` 后轮询 `emulator-<port>` 的 `sys.boot_completed=1`（默认 `boot_timeout=600`），随后复用 adb 后端的安装/启动/截图/输入命令；`sandbox.stop` 杀进程组。 |
| `android/waydroid` | `waydroid session start`、`waydroid app install`、`waydroid shell`、通过 `waydroid` 提供的 adb 通道截图/输入。 |
| `android/redroid` | Docker 跑 redroid 镜像，`-v /dev/binderfs` 或 `--privileged` 绑定，adb 连接 `localhost:<port>`。镜像必须本地存在。 |
| `android/qemu` | `qemu-system-x86_64`（`qemu_bin` 可配，`accel=auto|kvm|tcg`）引导 Android-x86 镜像并做 adb 端口转发，每轮 `adb connect` 重连并在 `boot_timeout` 内轮询 `sys.boot_completed`。 |
| `android/lite` | 暂存 + `parse_apk` 静态分析；`runnable=false`，错误/提示会说明为什么不能执行以及怎么启用真后端。 |
| `kylin/rootfs` | 继承 `linux/rootfs` 的命名空间 + chroot，rootfs 里是麒麟/openKylin 用户态；`prepare` 识别 `/etc/os-release`、`/etc/kylin-release` 等写入 `config.rootfs_os`；RPM 用纯 Python 解包器直接解到 rootfs 根。 |
| `kylin/native` | 麒麟构建的 ELF / RPM 载荷解到 `<sandbox>/root` 后在宿主 Linux 用户态执行（glibc 兼容范围内）。 |
| `kylin/lite` | 暂存 + RPM/DEB/ELF 静态分析（`analyzers/rpm.py` 纯 Python 读 RPM header + cpio/gzip/xz/zstd，拒绝路径穿越）。 |
| `harmony/hdc` | `hdc list targets` 探测；`hdc -t <serial> install -r <hap>`、`shell aa start -a <ability> -b <bundle>`、`shell bm uninstall -n <bundle>`、`shell snapshot_display` + `file recv` 截图、`shell uitest uiInput …` 输入；无公开 x86 模拟器，需真机/DevEco 模拟器。 |
| `harmony/lite` | 永远可用：暂存 HAP + `analyzers/hap.py` 解析 `module.json`/`pack.info`（bundleName、版本、API、abilities、permissions、ABIs、`$string:` 应用名解析、图标提取）；`runnable=false` 并给出 `hint`。 |

### 进程执行（`runtimes/proc.py`）

- `start_new_session=True` 让子进程成为进程组长，超时用 `os.killpg` 杀整组，避免孤儿进程；
- `RLIMIT_CORE=0`、`RLIMIT_FSIZE`、`RLIMIT_NOFILE` 限制资源；
- stdout/stderr 超过 `max_output_bytes` 时按 **head + tail** 截断（中间标注省略字节数），完整输出写入 `AISB_HOME/logs/<session_id>.log` 并通过 `output_ref` 返回；
- 返回结构：`exit_code/stdout/stderr/truncated/duration_ms/timed_out/output_ref`。

## 4. 存储模型

### 数据库（`aisb/core/db.py`）

SQLite，`journal_mode=WAL`、`synchronous=NORMAL`，每线程短连接。表：

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `sandboxes` | `id, name, runtime, backend, status, config` | 每沙箱一行；`config` 为 JSON（rootfs 路径、display、network 等） |
| `sessions` | `id, sandbox_id, cwd, env` | 持久化工作目录与环境，供后续 exec 复用 |
| `packages` | `id, sandbox_id, runtime, name, version, arch, format, sha256, size, install_path, entry, entry_type, runnable, meta, prev_version, prev_sha256, prev_meta` | 每沙箱内 `name` 唯一；`prev_*` 支撑一键回滚 |
| `package_files` | `pkg_id, path, size, mode` | 安装文件清单，卸载与快照回滚用 |
| `snapshots` | `id, sandbox_id, label, path, size, sha256, meta` | 快照文件与清单 |
| `events` | `id, ts, kind, tool, sandbox_id, summary, data` | 追加式审计日志；`kind` 以 `.` 结尾可前缀过滤 |
| `memories` | 见 `docs/MEMORY.md` | 长期记忆，FTS5 触发器同步 |
| `memory_links` | `src, dst, relation` | 记忆间有向关系 |
| `kv` | `k, v` | 杂项状态（如 schema 版本、FTS 初始化标记） |

事件 kind 约定：`sandbox.created`、`sandbox.exec`、`package.install`、`package.upgrade`、`package.rollback`、`package.uninstall`、`package.launch`、`sandbox.snapshot`、`sandbox.restore`、`memory.*` 等（`events.tail(kind="package.")` 可按前缀过滤）。

### Blob 存储

`AISB_HOME/blobs/<sha256[:2]>/<sha256>`：内容寻址、只写一次、天然去重；`put_bytes` 先写临时文件再 `os.replace` 原子落盘。安装包、快照、截图都在内部用 SHA-256 校验。

### 快照格式

`snapshot_create` 生成 `AISB_HOME/snapshots/<sandbox_id>/<snapshot_id>.tar.gz`，同时记录 SHA-256；可选 `include_memory=true` 把当前全部记忆一并打包：

```
__aisb_snapshot__.json      # {id, sandbox_id, runtime, backend, config, packages[], created_at, label, memory?}
workspace/…                 # 沙箱工作区
home/…                      # 沙箱 home
root/…                      # rootfs / 安装产物（按后端存在）
wineprefix/…                # Wine 前缀（windows/wine 后端）
```

排除项：`tmp/ cache/ data/ config/ import/` 与 `*.lock`。`snapshot_restore` 先校验文件哈希，再解包到临时目录（拒绝绝对路径、`..`、指向外部的链接），停止 display，原子替换沙箱目录，恢复 `packages` 表与沙箱 config，可选导入记忆，清空 `sessions`；最后发出 `sandbox.restore` 事件。`policy.max_snapshots_per_sandbox` 限制数量（默认 10，超出自动淘汰最旧）。

## 5. 自描述与源码公开

- `system.manifest`：入口点（CLI/MCP/HTTP）、运行时矩阵、全部工具 Schema + `source` 指针、推荐工作流、限制、可选 `include_source=true` 附源码地图。
- `system.source_tree`：遍历仓库白名单目录（`aisb/ docs/ examples/ scripts/ tests/ skills/ docker/ .github/` 与根文件如 `README.md`、`pyproject.toml`），返回 `path/size/sha256/lines`，Python 文件附 AST 提取的 `symbols`（类/函数及行号）。
- `system.read_source`：读取任意白名单文件，支持 `start/end/max_lines`（1-based 闭区间），返回带行号文本与 `next` 续读指针。
- 白名单校验拒绝 `..`、绝对路径、符号链接逃逸与白名单外路径（`E_POLICY_DENIED`）。
- MCP 资源把以上三者映射为 `aisb://manifest`、`aisb://source/tree`、`aisb://source/{path}`；HTTP 为 `/ai/manifest`、`/source/tree`、`/source/<path>`。

## 6. 扩展点

1. **加一个工具**：在 `aisb/api/tools.py` 用 `@tool(...)` 写 handler，Schema 用 `obj()`/`S()` 构造；`cli.py` 若要暴露再加一个子命令。MCP/HTTP/清单自动生效。
2. **加一个后端**：在 `runtimes/<runtime>.py` 实现 `backends()` 分支与 `install/launch/uninstall/exec`，在 `runtimes/__init__.py` 注册；`system.doctor` 会自动探测并用 `hint` 告诉 AI 如何启用。若是新运行时，同步 `sandbox.create` 的枚举与 `policy.allowed_runtimes`。
3. **加一种包格式**：在 `packages/analyzers/__init__.py` 的 `sniff_format`/`RUNTIME_FORMATS`/`analyze_package` 增加识别与分析，在对应 runtime 的 `install()` 加处理分支，并加入 `policy.allowed_package_formats` 默认值。

测试覆盖见 `tests/`（57 个用例），贡献流程见 [`CONTRIBUTING.md`](../CONTRIBUTING.md)。
