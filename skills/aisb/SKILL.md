---
name: aisb
description: 在 Linux 云主机上用 aisb 运行 Linux / Windows(Wine) / Android(lite/adb/waydroid/redroid/qemu) 应用，安装或卸载第三方安装包（APK/EXE/MSI/DEB/AppImage/tar.gz/zip/直接粘贴的 base64），操作无头 GUI（截图/点击/输入），并使用内置 AI 记忆库存取长期事实。当用户要求在沙箱中跑应用、安装/测试某平台的包、需要 GUI 自动化、或要把安装包交给 AI 处理时使用。
---

# aisb — AI 原生多系统沙箱

`aisb` 部署在 Linux 主机上，向下调用 Linux 命名空间/chroot/Docker、Wine/QEMU、adb/emulator/waydroid/redroid、hdc（纯血鸿蒙）与麒麟 rootfs；向上通过 **MCP（`aisb mcp`）**、**HTTP（`aisb serve`）** 或 **CLI（`aisb ...`）** 暴露 59 个 JSON 工具。所有源码对你开放：`system.read_source` / `aisb source <path>` 可直接读实现。

## 第一步（每次都做）

1. `system.doctor {brief:true}` 或 `aisb doctor` —— 先看这台机器哪些后端可用、各自 `hint` 是什么。**不要在没有检查前就说“做不到”**。
2. `memory.context {query:"<任务关键词>"}` —— 拉取与任务相关的历史记忆（用户偏好、以前成功的流程）。
3. 不确定工具参数时：`system.tools {full:true}` 或 `system.manifest`（带工作流、限制、源码指针）。

## 核心流程

### 1. 创建/复用沙箱

```json
{"tool":"sandbox.create","arguments":{"runtime":"linux"}}          // 或 "windows" / "android" / "kylin" / "harmony"
{"tool":"sandbox.create","arguments":{"runtime":"android","backend":"lite"}}
```

`data.id` 就是 `sandbox_id`（形如 `sb_xxxxxxx`）。也可以 `sandbox.list` 看已有的。`backend` 不填会自动选最佳可用后端，兜底是 `lite`（只暂存+分析，不执行）。

### 2. 安装包（路径 / URL / 用户粘贴的 base64）

- 用户把 base64 粘给你（可能带换行、空格、`data:` 前缀）：

  ```json
  {"tool":"pkg.install_b64","arguments":{"sandbox_id":"sb_…","data_b64":"<粘贴内容>","filename":"app.apk"}}
  ```

- 本地路径或 URL：`pkg.install {sandbox_id, source:"/path/app.deb"}` 或 `{"source":"https://…/app.exe"}`。
- 返回里看三样：`data.package.format`、`data.runnable`、`data.hint`。
  - `runnable=true` → `pkg.launch {sandbox_id, name}` 运行。
  - `runnable=false` → **原样转述 `hint`**，不要声称已运行。常见于 `android/lite`（未启用 Android 后端）或 `windows/lite`（没有 Wine）。

**生命周期**：`pkg.upgrade`（保留上一版本）→ `pkg.rollback`（可反复切换）→ `pkg.uninstall`。同版本重复安装是幂等的；降级会被拒绝（`E_VERSION_DOWNGRADE`）；同版本不同内容需 `force:true`。

### 3. 运行与交互

- 普通命令：`sandbox.exec {sandbox_id, cmd:"uname -a"}` 或数组形式 `{"cmd":["ls","-la"]}`；多步用 `sandbox.exec_batch {sandbox_id, commands:[…]}`。
- 文件：`sandbox.fs_write / fs_read / fs_list / fs_write_many`（只能访问沙箱 `workspace/` 与 `home/`）。
- Windows 控制台程序：`pkg.launch` 同步返回 `exit_code/stdout/stderr`。
- **GUI（Windows/Wine）**：`pkg.launch` 默认分离启动并自动起 Xvfb，返回 `pid/display` 和提示。然后：

  ```text
  display.windows {sandbox_id}            → 找窗口标题与几何
  display.screenshot {sandbox_id}         → 返回 PNG（MCP 下是图片，直接看）
  display.click {sandbox_id, x, y}        → 点击
  display.type / display.key              → 文本 / 按键（"Return"、"ctrl+s"、"alt+F4"）
  display.screenshot                      → 再截图确认
  ```

- **Android（真后端）**：`android.screenshot {sandbox_id}`、`android.input {sandbox_id, action:"tap"|"swipe"|"text"|"key", …}`；`lite` 后端会返回 `E_RUNTIME_UNAVAILABLE` 与启用方法。

### 4. 记忆（长期事实）

- 值得记的：用户偏好、项目事实、验证过的流程、产物位置、做完的结论。
- 不该记的：大段命令输出（用 `sandbox.fs_write` 存文件，然后记路径）。
- 写法：

  ```json
  {"tool":"memory.put","arguments":{"content":"用户偏好简体中文回答","namespace":"profile","key":"user.lang","tags":["preference"],"importance":0.9}}
  {"tool":"memory.put","arguments":{"content":"aisb 的 GUI 截图流程已验证：launch→display.screenshot→click","kind":"procedure","namespace":"project.aisb"}}
  ```

- 任务开始 `memory.context`，结束后 `memory.put` 一条简洁结论。同主题更新用相同 `key`，不要堆叠过时事实。

## 工具速查（59 个，完整 Schema 见 `system.tools {full:true}`）

| 组 | 工具 |
| --- | --- |
| system | `system.info` `doctor` `tools` `manifest` `source_tree` `read_source` `config` |
| sandbox | `create` `list` `inspect` `start` `stop` `delete` `exec` `exec_batch` `fs_write` `fs_write_many` `fs_read` `fs_list` `fs_stat` `fs_delete` `snapshot_create` `snapshot_list` `snapshot_restore` `snapshot_delete` |
| pkg | `install` `install_b64` `upgrade` `rollback` `uninstall` `launch` `list` `inspect` |
| memory | `put` `get` `search` `context` `list` `forget` `link` `related` `stats` `export` `import` `consolidate` `journal` |
| display | `start` `stop` `status` `screenshot` `click` `move` `type` `key` `scroll` `windows` |
| android | `screenshot` `input` |
| events | `tail` |

统一返回信封：成功 `{"ok":true,"tool":"…","data":{…},"duration_ms":N}`；失败 `{"ok":false,"error":{"code":"E_…","message":"…","hint":"…","retryable":false}}`。**失败先读 `hint`**，它通常已经写明下一步该调什么。

常见错误码：`E_INVALID_INPUT`（改参数）、`E_NOT_FOUND`（先 list）、`E_CONFLICT`、`E_RUNTIME_UNAVAILABLE`（读 hint / 换后端）、`E_TIMEOUT`（加 `timeout` 或拆分）、`E_POLICY_DENIED`、`E_VERSION_DOWNGRADE`（用 rollback）、`E_NOT_EMPTY`（删沙箱带 `force:true`）。

## CLI 速查

```bash
aisb doctor
aisb sb create -r windows            # 输出 JSON；sandbox id 在 .data.id
aisb pkg install sb_xxx ./app.exe --run
aisb pkg launch sb_xxx app -- --arg value
aisb exec sb_xxx -- ls -la           # 或 aisb exec sb_xxx -c 'echo hi'
aisb mem context '任务描述' --budget 1200
aisb snapshot create sb_xxx --label before
aisb display screenshot sb_xxx
aisb events --limit 20
aisb mcp                             # MCP stdio 服务器
aisb serve --port 8787               # HTTP JSON API
```

## 硬规则

1. **先看 `runnable` 与 `hint`**。`lite` 后端装包成功 ≠ 能运行；不要把“已暂存/已分析”说成“已运行”。
2. **行不通就换后端或换路径**：`windows/wine` 不可用时可试 `lite` 做静态分析；`android/lite` 不可用时检查 `system.doctor` 的 `adb`/`emulator`/`waydroid`/`redroid`/`qemu` 提示（无 KVM 云主机用 `emulator` 或 `scripts/setup_android_host.sh`），而不是反复重试同一失败调用。
3. **不要暴力重试**：同一参数失败两次就停下来读错误、读源码（`system.read_source`）、或询问用户。
4. **大包不要整段 base64 塞进对话**：让用户给路径/URL，或先 `sandbox.fs_write` 写入再 `pkg.install`。小包（< 几 MB）可直接 `pkg.install_b64`。
5. **不要删除用户数据**：`sandbox.delete` 需要 `force` 才能删含包的沙箱；快照是恢复手段，重要操作前先 `snapshot_create`。
6. **不要暴露/记录凭据**：`http_token`、用户隐私不要写进 `memory.put`。
7. **不确定就问**：目标平台/包来源不明、或涉及不可信程序执行时，向用户确认（Wine/native 不是安全沙箱，见 `docs/SECURITY.md`）。

## 参考

- `README.md`、`docs/AI_PROTOCOL.md`（信封/入口/工作流）
- `docs/ARCHITECTURE.md`（分层与数据流）
- `docs/ANDROID.md`、`docs/WINDOWS.md`（各后端前置与排障）
- `docs/MEMORY.md`、`docs/SECURITY.md`
- 源码任意文件：`system.read_source {path:"aisb/api/tools.py", start:1, end:120}`
