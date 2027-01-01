# AI 协议与操作接口（AI Protocol）

`aisb` 只面向一类用户：**会调用工具的 AI Agent**。因此每个入口、每个返回值、每个错误都按机器可解析设计。本文是完整协议参考。

## 1. 统一信封

任何入口（MCP / HTTP / CLI）调用任何工具，成功时：

```json
{
  "ok": true,
  "tool": "pkg.launch",
  "data": { "exit_code": 0, "stdout": "hello\n", "stderr": "", "duration_ms": 41 },
  "duration_ms": 47
}
```

失败时：

```json
{
  "ok": false,
  "tool": "pkg.launch",
  "error": {
    "code": "E_NOT_FOUND",
    "message": "package not installed: demo",
    "hint": "Call pkg.list {sandbox_id} to see installed packages.",
    "retryable": false,
    "details": { "sandbox_id": "sb_xxx", "name": "demo" }
  },
  "duration_ms": 2
}
```

- `error.details` 可选；`hint` 总是尽量给出**下一步可执行动作**（该调哪个工具、该跑哪条命令）。
- 工具成功返回的业务对象直接放在 `data` 下；`MCP` 的 `tools/call` 结果把 `data` 序列化为 `content: [{"type":"text","text":"..."}]`，图像工具额外附加 `{"type":"image","mimeType":"image/png","data":"<base64>"}`。
- `duration_ms` 便于 AI 发现慢调用并调整 `timeout`。

### 错误码表

| 码 | HTTP | 含义 | Agent 应做什么 |
| --- | --- | --- | --- |
| `E_INVALID_INPUT` | 400 | Schema 校验失败 / 参数越界 | 读 `message` 修正参数，不要重试同一请求 |
| `E_NOT_FOUND` | 404 | 沙箱 / 包 / 记忆 / 文件不存在 | 先 `*.list` 确认 ID |
| `E_CONFLICT` | 409 | 状态冲突（同版本不同内容、重名等） | 读取 `details` 决定 upgrade / 换名 / 删除 |
| `E_CHECKSUM` | 409 | 快照或 blob 校验失败 | 重新创建或重新下载 |
| `E_POLICY_DENIED` | 403 | 策略不允许（运行时/格式/路径） | 改参数或让用户改 `config.json` |
| `E_RUNTIME_UNAVAILABLE` | 409 | 后端不可用或包不可执行 | 读 `hint`，或 `system.doctor` 查替代后端 |
| `E_BACKEND` | 502 | 后端命令失败（wine/chroot/docker/adb…） | 读 `details`，多数需修环境 |
| `E_TIMEOUT` | 504 | 执行超时（可重试） | 增大 `timeout` 或拆分任务 |
| `E_LIMIT` | 413 | 超出限制（包大小、输出等） | 读 `details.limit` |
| `E_VERSION` | 409 | 版本比较失败（降级、无法解析） | 用 `pkg.rollback` 而非强行降级 |
| `E_AISB` | 400 | 其他业务错误 | 读 `message` |
| `E_INTERNAL` | 500 | 未预期异常（aisb 的 bug） | 用 `system.read_source` 读 `details`/提示的源码位置，并上报 |

业务细分码（都在 `error.code` 中返回，HTTP 状态通常为 409 或 400）：

| 码 | 含义 |
| --- | --- |
| `E_NOT_EMPTY` | 删除沙箱时仍有已安装包；传 `force=true` 或先卸载 |
| `E_NO_ROLLBACK` | 该包没有上一版本可回滚 |
| `E_SAME_VERSION_DIFFERENT_PAYLOAD` | 同版本但内容不同；确认后传 `force=true` |
| `E_VERSION_DOWNGRADE` | 试图降级；改用 `pkg.rollback` 或传 `force=true` |
| `E_FORMAT_MISMATCH` | 包格式与目标运行时/沙箱不匹配 |
| `E_SANDBOX_STOPPED` | 沙箱已停止，先 `sandbox.start` |
| `E_BLOB_MISSING` | 包内容引用的 blob 不存在（数据被清理） |
| `E_IS_DIR` | 期望文件但路径是目录（或反之） |

校验错误消息形如 `$.mode: must be one of ['hybrid', 'fts', 'vector', 'recent']`，`$` 是出错的参数路径。

## 2. 三种入口

### 2.1 MCP stdio（推荐给支持 MCP 的客户端）

```bash
aisb mcp            # 读 stdin 写 stdout，每行一条 JSON-RPC 2.0
```

支持的方法：`initialize`、`ping`、`tools/list`、`tools/call`、`resources/list`、`resources/templates/list`、`resources/read`、`prompts/list`、`prompts/get`；通知类消息（无 `id`）不返回。

协议版本协商顺序：`2025-06-18`、`2025-03-26`、`2024-11-05`（客户端请求其他版本时返回服务端支持的最新版）。

服务端 `instructions` 会提示模型：先 `system.doctor`，失败时读 `hint`，永远不要声称未真实执行的事成功（`runnable` 必须核对）。

**资源**

| URI | 内容 |
| --- | --- |
| `aisb://manifest` | 完整清单（等同 `system.manifest`，带源码地图） |
| `aisb://source/tree` | 源码树（每个文件的 sha256/行数/符号） |
| `aisb://readme` | `README.md` |
| `aisb://prompts/quickstart` | 快速上手提示词 |
| `aisb://source/{path}`（模板） | 任意白名单源码/文档/测试文件 |

**提示词**

- `aisb-quickstart`（参数 `goal`）：发现 → 记忆召回 → 建沙箱 → 装包 → 验证 → 记笔记的推荐循环。
- `aisb-install-pasted-package`（参数 `runtime`）：处理用户粘贴的 base64 / 路径 / URL 安装包，并要求如实报告 `runnable`。

**tools/call 示例**

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"sandbox.create","arguments":{"runtime":"linux"}}}
```

工具不存在时返回 JSON-RPC 错误 `-32602`；业务错误返回 `result` 内 `isError: true` 的文本信封（让模型能读到 `hint`）。

### 2.2 HTTP JSON

```bash
aisb serve --host 127.0.0.1 --port 8787
# 生产建议：AISB_HTTP_TOKEN=<secret> aisb serve 或 config.json 里设 "http_token"
```

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 存活探测（不需要 token），返回版本与工具数 |
| `GET /` | 浏览器概览页（入口、cURL 示例、工具表） |
| `GET /docs` | 同概览页 |
| `GET /ai/manifest?source_map=1` | 完整清单 |
| `GET /ai/tools?full=1&group=<g>` | 工具表（`full=1` 带 Schema） |
| `GET /openapi.json` | OpenAPI 3.0（可直接导入支持 OpenAPI 的 Agent 框架） |
| `GET /source/tree` | 源码树 |
| `GET /source/<path>?start=&end=&max_lines=` | 读源码 |
| `GET /ai/events?limit=&kind=` | 审计事件 |
| `POST /ai/call`（别名 `/tools/call`、`/v1/call`） | `{"tool":"…","arguments":{…}}`，也接受 `{"name":"…","arguments":{…}}` |

鉴权：配置了 `http_token` 或环境变量 `AISB_HTTP_TOKEN` 时，除 `/health` 外均需 `Authorization: Bearer <token>`；否则返回 401 信封。请求体上限 160 MiB；未知路由返回 404 信封。

```bash
curl -s -X POST localhost:8787/ai/call -H 'content-type: application/json' \
  -d '{"tool":"sandbox.exec","arguments":{"sandbox_id":"sb_xxx","cmd":"echo hi"}}'
```

### 2.3 CLI

CLI 每个子命令最终调用同名工具，输出同样的信封（默认缩进 JSON，`--compact` 单行）。`--` 之后的参数作为 `argv` 传给 `exec`/`pkg launch`：

```bash
aisb --home /data/aisb doctor
aisb sb create --runtime android --backend lite --name demo
aisb sb list
aisb exec sb_xxx -c 'echo hello'          # -c 走 shell；也可 aisb exec sb_xxx -- ls -la
aisb exec sb_xxx -- sh -c 'echo hi' 
aisb pkg install sb_xxx ./app.apk
aisb pkg install sb_xxx --b64 "$B64" --filename data.apk   # 或 aisb pkg install-b64 sb_xxx "$B64" --filename data.apk
aisb pkg launch sb_xxx app -- --flag value
aisb pkg upgrade sb_xxx app ./app-2.apk
aisb pkg rollback sb_xxx app
aisb pkg uninstall sb_xxx app
aisb mem put '用户偏好简体中文' --tags preference --namespace profile
aisb mem search '中文偏好' --mode hybrid
aisb mem context '当前任务' --budget 1200
aisb snapshot create sb_xxx --label baseline
aisb snapshot restore snap_xxx
aisb display screenshot sb_xxx
aisb display click sb_xxx 640 400
aisb android screenshot sb_xxx
aisb events --limit 20
aisb serve --port 8787
aisb mcp
```

> CLI 不负责解析复杂 JSON 参数；批量/复杂操作请用 HTTP 或 MCP。

## 3. 工具目录（59 个）

| 组 | 工具 | 用途 |
| --- | --- | --- |
| system | `system.info` `system.doctor` `system.tools` `system.manifest` `system.source_tree` `system.read_source` `system.config` | 自描述、能力探测、源码阅读 |
| sandbox | `sandbox.create` `list` `inspect` `start` `stop` `delete` `exec` `exec_batch` `fs_write` `fs_write_many` `fs_read` `fs_list` `fs_stat` `fs_delete` `snapshot_create` `snapshot_list` `snapshot_restore` `snapshot_delete` | Linux/Windows/Android 沙箱生命周期、执行、文件、快照 |
| pkg | `pkg.install` `install_b64` `upgrade` `rollback` `uninstall` `launch` `list` `inspect` | 安装包全生命周期 |
| memory | `memory.put` `get` `search` `context` `list` `forget` `link` `related` `stats` `export` `import` `consolidate` `journal` | AI 长期记忆 |
| display | `display.start` `stop` `status` `screenshot` `click` `move` `type` `key` `scroll` `windows` | Xvfb 虚拟显示与输入合成 |
| android | `android.screenshot` `android.input` | 真实 Android 后端的屏幕与输入 |
| events | `events.tail` | 审计日志 |

完整 Schema 以 `system.tools {"full": true}` 或 `GET /ai/tools?full=1` 为准；每一项都带 `source: {file, line}`。

## 4. 推荐工作流

### 4.1 通用任务开场

```text
1. system.doctor {brief:true}          # 先看这台机器能跑什么
2. memory.context {query:"<任务关键词>"}  # 拉取与任务相关的历史记忆
3. system.manifest                     # 需要细节时读清单（含工作流与限制）
4. sandbox.list → sandbox.create {runtime}
5. pkg.install / pkg.install_b64 → 检查 data.runnable 与 data.hint
6. pkg.launch → 根据 exit_code/stdout 判断；GUI 用 display.screenshot / click
7. memory.put 记录可复用的结论；不是所有中间输出都值得记
```

### 4.2 处理用户粘贴的安装包

```text
1. 看内容前缀/长度：base64（可能带换行、空白、data: URI）→ pkg.install_b64 {sandbox_id, data_b64, filename?}
   已经是路径或 URL → pkg.install {sandbox_id, source}
2. 读返回的 package.format / package.runnable / hint
3. runnable=true → pkg.launch {sandbox_id, name, argv?}
   runnable=false（例如 android/lite）→ 原样转述 hint，不要声称“已运行”
4. 升级：pkg.upgrade；回滚：pkg.rollback；卸载：pkg.uninstall
```

`pkg.install_b64` 会按扩展名与魔数嗅探格式，容忍换行/空格/`data:` 前缀/URL-safe base64；非法 base64 返回 `E_INVALID_INPUT`。`filename` 建议提供（决定某些安装器的处理方式与默认包名），但不提供时按魔数识别。`sandbox.create` 的 `data` 就是沙箱对象本身（`data.id`）。

### 4.3 GUI 应用（Windows/Wine、X11）

```text
1. pkg.launch（GUI 默认 detached，返回 pid 与 display 信息）
2. display.windows 找到窗口标题与几何（或等 1–2 秒再查）
3. display.screenshot → 查看图片，确定按钮坐标
4. display.click → 再 screenshot 验证
5. 菜单/输入使用 display.key（"Return"、"ctrl+s"、"alt+F4"）与 display.type
6. 结束后 sandbox.stop 会停掉 Xvfb
```

MCP 客户端里 `display.screenshot` 直接返回图片内容，模型可以“看”到结果，无需手工读文件。

### 4.4 迁移与复用

- 整个 `AISB_HOME` 可打包搬到另一台 Linux 主机（数据库、blob、沙箱目录都是相对路径）。
- `sandbox.snapshot_create {include_memory:false}` 做检查点；`snapshot_restore` 回滚代码与已装包。
- `memory.export` / `memory.import` 迁移记忆（JSON 或 JSONL）。

## 5. 批处理与省 token

- `sandbox.exec_batch {sandbox_id, commands:[...]}`：一次调用顺序执行多个 shell 步骤（字符串或 `{cmd,cwd,timeout}`），默认失败即停（`stop_on_error=false` 可继续），返回每步结果。适合“配置环境 → 安装 → 运行 → 验证”链条。
- `sandbox.fs_write_many`：一次写多个文件（`content` 文本或 `data_b64`）。
- `memory.context`：一次拿到带预算的记忆摘要，而不是多次 `search`。
- 输出截断：`max_output_bytes` 默认 256 KiB，按 head+tail 保留并通过 `output_ref` 指向完整日志文件；需要全文时用 `sandbox.fs_read` 读该日志。

## 6. 审计与可复现

- `events.tail {limit, kind?}` 返回最近事件（时间倒序），`kind` 以 `.` 结尾按前缀过滤（如 `package.`）。
- 快照带 SHA-256；blob 以 SHA-256 寻址；`system.source_tree` 返回每个源码文件哈希，可与安装版本比对，确认“实际运行的代码”。
- 每次调用的 `duration_ms` 与 `tool` 都在信封里，便于追踪性能与失败点。
