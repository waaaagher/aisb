# 鸿蒙运行时（HarmonyOS / 纯血鸿蒙 HarmonyOS NEXT）

`harmony` 运行时面向**纯血鸿蒙（HarmonyOS NEXT，API 12+，.hap/.app 包，ArkTS/Stage 模型）**。和 Android 运行时一样分两层：

| 后端 | 前置条件 | 真实执行 | 说明 |
| --- | --- | --- | --- |
| `hdc` | DevEco Studio / 命令行工具 `hdc` + 一台已开启 USB 调试并信任的鸿蒙真机（或官方 DevEco 模拟器） | ✅ | 通过 `hdc` 安装 HAP、启动 Ability、截图、注入输入、`shell` |
| `lite` | 无 | ❌（仅暂存+分析） | 永远可用：纯 Python 解析 HAP，记录安装清单，演练升级/回滚/卸载 |

`auto` 优先级：`hdc`（`hdc list targets` 有在线设备且状态正常）→ `lite`。

> **能力边界（诚实声明）**：截至 aisb 0.2.0，华为**没有公开**可在无 GUI 的 x86 Linux 云主机里无人值守运行的 HarmonyOS NEXT 模拟器镜像；官方模拟器只随 DevEco Studio（Windows/macOS，带 GUI）提供，需要华为开发者账号授权。因此纯 Linux 云主机上 `harmony` 自动落到 `lite`（暂存 + 静态分析），`pkg.launch` 会明确返回 `E_RUNTIME_UNAVAILABLE` 与 `hint`，不会假装启动成功。要真实运行，请接一台鸿蒙真机（`hdc` 能列出设备）或把沙箱指向运行着 hdc 的设备网络地址（`hdc tconn ip:port`）。

## 先看状态

```bash
aisb doctor                 # runtimes.harmony.backends 中 hdc 的 available / version / targets
aisb sb create --runtime harmony          # AUTO：有 hdc 设备走 hdc，否则 lite
aisb sb create --runtime harmony --backend lite
aisb sb create --runtime harmony --backend hdc --config '{"hdc_serial":"<connect key>"}'
```

## 包格式与静态分析（所有后端都做）

`pkg.install` / `pkg.inspect` 支持 `.hap`（HarmonyOS Ability Package，本质是 zip）以及由 `.app` 拆出的单个 HAP。解析器是纯 Python：`aisb/packages/analyzers/hap.py`，不依赖 DevEco。

`meta` 中包含：

- `format="hap"`、`package`（bundleName）、`version_code`、`version_name`、`api_version`（minAPIVersion / compatibleSdkVersion）
- `label`（从 `module.strings` / `resources/base/element/string.json` 解析 `$string:xxx` 得到的应用名）、`launch_activity`（main ability 的 `bundleName/EntryAbility` 形式）
- `abilities[]`、`permissions[]`（`requestPermissions[].name`）、`device_types[]`、`bundle_type`、`debug`
- `runnable`；lite 模式下还有 `staged`、`reason`、`install_hint`、`icon_workspace_path`（`resources/base/media/app_icon.png` 等提取到沙箱 workspace）
- 顶层/仓库内的 `pack.info` 也会被读取来补全 `bundle_name/version`；对不是合法 HAP 的 zip 返回 `ok=false` 与原因而不是抛异常。

## hdc 后端：aisb 实际执行的命令

`hdc` 自动查找顺序：`harmony.hdc`（或 `android.hdc`）配置 → `$OHOS_SDK_HOME` / `$HARMONY_SDK_HOME` / `$HOS_SDK_HOME` 下的 toolchains → `PATH` 里的 `hdc` → `~/command-line-tools/sdk/default/openharmony/toolchains/hdc`、`~/Huawei/Sdk/openharmony/*/toolchains/hdc`、`/opt/harmony/hdc`。`hdc` 来自 DevEco Studio 或 HarmonyOS Command Line Tools。

| 动作 | 命令 |
| --- | --- |
| 探测 | `hdc list targets`（目标列表；`Empty` 表示未连接） |
| 多设备选择 | `hdc -t <serial> …`（沙箱 `config.hdc_serial` 优先，其次 `harmony.hdc_serial`，否则第一个在线设备） |
| 安装 | `hdc -t T install -r <hap>`（要求输出含 `success`） |
| 启动 | `hdc -t T shell aa start -a <mainAbility> -b <bundleName>`（`mainAbility` 来自 `module.json` 的 `mainElement` / 首个 abilities 项） |
| 卸载 | `hdc -t T shell bm uninstall -n <bundleName>`（要求输出含 `success`） |
| 截图 | `hdc -t T shell snapshot_display -f /data/local/tmp/aisb_<ms>.jpeg` → `hdc -t T file recv <remote> <local>` → `hdc -t T shell rm -f <remote>`，返回 JPEG 的 path/size/sha256 |
| 输入 | `hdc -t T shell uitest uiInput click <x> <y>` / `swipe <x1> <y1> <x2> <y2> <ms>` / `inputText <text>` / `keyEvent <key>`（`keycode` 支持 `KEYCODE_HOME`→`Home`、`KEYCODE_BACK`→`Back`） |
| exec | `hdc -t T shell <cmd>` |

> 不同 OpenHarmony 版本的 `uitest` / `snapshot_display` 子命令略有差异（例如 jpeg 输出、`keyEvent Back` 常量名）。aisb 的 hdc 后端把命令与退出码原样写入返回的 `meta.commands`/`stderr`，失败时带 `hint`；请以你的设备 `hdc shell uitest help` 输出为准。

### 真机 / 模拟器准备

1. 鸿蒙设备：设置 → 关于手机 → 连点版本号开启开发者模式 → 开发者选项 → USB 调试；用数据线连 Linux 主机。
2. 安装 `hdc`（DevEco Studio 的 toolchains 目录，或 HarmonyOS Command Line Tools for Linux），确认 `hdc list targets` 显示一串设备标识；首次连接需在设备弹窗点“信任”。
3. 远程/网络设备：`hdc tconn <ip>:<port>`（设备需支持 hdc over TCP）。然后 `aisb sb create --runtime harmony --backend hdc --config '{"hdc_serial":"<hdc list targets 里显示的标识>"}'`。
4. 官方模拟器：DevEco Studio → Device Manager 创建 Phone 模拟器并启动，本机 `hdc list targets` 能列出 `127.0.0.1:<port>` 时同样走 `hdc` 后端。

### 配置

```json
{
  "harmony": { "hdc": "/path/to/hdc", "hdc_serial": "<connect key>" },
  "policy": { "allowed_runtimes": ["linux", "windows", "android", "kylin", "harmony"] }
}
```


## 常见问题

- `no hdc target connected`：`hdc list targets` 为空或全是 `Offline`；确认 USB 调试与信任弹窗，必要时 `hdc kill -r && hdc start`。
- `hdc install failed`：签名/权限问题（HarmonyOS NEXT 安装未签名 HAP 需开发者证书签名，或设备开启开发者模式允许安装调试包）；HAP 需与设备 API 版本兼容（`api_version` / `compatibleSdkVersion`）。
- `pkg.launch` 返回 `E_RUNTIME_UNAVAILABLE ... lite mode`：宿主没有 hdc 设备，见上文“能力边界”。可以先用 `lite` 做包分析、图标提取、升级/回滚演练。
- 截图黑屏/失败：部分设备需先 `hdc shell power-shell wakeup` 唤醒再 `snapshot_display`；`uitest uiInput` 需在 UI 测试模式下可用。

## 包生命周期（lite 后端同样可用）

`pkg.install`（暂存 HAP + 解析 + 提取图标）→ `pkg.inspect` → `pkg.upgrade`（新版本号）→ `pkg.rollback` → `pkg.uninstall` 全链路在 lite 下工作，记录写入沙箱 SQLite `packages` 表并产生 `package.*` 审计事件。
