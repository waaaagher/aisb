# Windows 运行时

`windows` 运行时让 Linux 云主机上的 AI 安装并运行 Windows 程序。默认后端是 **Wine**（无需 Windows 许可，控制台与 GUI 都能跑，GUI 由 Xvfb 虚拟屏承载并可由 AI 截图/点击）；另有 **QEMU** 完整虚拟机（仅生命周期，适合人工 RDP 接入）和 **lite**（只暂存 + PE 静态分析）。

| 后端 | 前置条件 | 真实执行 | 说明 |
| --- | --- | --- | --- |
| `wine` | `wine` / `wine64`（Debian/Ubuntu 包即可），可选 `xvfb-run` | ✅ | 每沙箱独立 `WINEPREFIX`，`win64` 架构 |
| `qemu` | `qemu-system-x86_64` + 自备 Windows qcow2 镜像 | ⚠️ 仅 VM 生命周期 | 无自动安装/桌面自动化；用于人工 RDP |
| `lite` | 无 | ❌（仅暂存 + 分析） | 自动兜底，`runnable=false` + `hint` |

`aisb doctor` 会显示 Wine 版本、路径，以及 QEMU 镜像是否配置。

## 快速开始（Wine）

```bash
sudo apt-get install -y wine64 wine xvfb xdotool imagemagick   # Debian/Ubuntu 12/13 系
aisb doctor | python3 -c 'import sys,json;print([b for b in json.load(sys.stdin)["data"]["runtimes"]["windows"]["backends"] if b["name"]=="wine"])'

WID=$(aisb sb create --runtime windows | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["id"])')

# 控制台程序：同步运行并返回 stdout / exit_code
aisb pkg install "$WID" ./examples/hello-windows.exe
aisb pkg launch "$WID" hello-windows -- --name world

# GUI 程序：默认分离启动在 Xvfb 虚拟屏上
aisb pkg install "$WID" ./examples/hello-windows-gui.exe
aisb pkg launch "$WID" hello-windows-gui
aisb display windows "$WID"      # 找到标题为 "aisb demo" 的窗口
aisb display screenshot "$WID"   # PNG 存到沙箱 workspace/screenshots/
aisb display click "$WID" 640 400
```

`examples/hello-windows.c` 与 `examples/hello-windows-gui.c` 是仓库自带的测试程序，已用 `x86_64-w64-mingw32-gcc` 编好 `.exe` 一并提交。

## 前缀与文件布局

```
AISB_HOME/sandboxes/<sid>/
├── wineprefix/          # WINEPREFIX（首次安装/启动时由 wineboot -i 初始化）
│   ├── system.reg
│   ├── drive_c/aisb/apps/<name>/<file>.exe   # 便携 exe / 安装器本体
│   ├── drive_c/aisb/msi/<file>.msi
│   └── drive_c/Program Files/...              # 安装器释放的程序
├── wineprefix/wine.lock # flock 串行化同沙箱的 Wine 操作
├── home/                # HOME
├── workspace/           # AI 工作区（截图在 workspace/screenshots）
└── cache/ config/ data/ # XDG 重定向，避免污染宿主 ~/.wine
```

环境变量（`WindowsRuntime._env`）：`WINEPREFIX=<sandbox>/wineprefix`、`WINEARCH=win64`、`WINEDEBUG=-all`、`WINEDLLOVERRIDES=mscoree,mshtml=;winemenubuilder.exe=d;winedbg.exe=d`、`LANG/LC_ALL=C.UTF-8`、`XDG_*_HOME` 指向沙箱目录；**刻意不设置 `TMPDIR`/`TMP`/`TEMP`**——Wine 9 的 `wineboot` 在 `TMPDIR` 指向自定义目录时会以 `free(): invalid pointer` 崩溃（本仓库踩过的坑，已在代码注释标注）。

> `winecfg` 默认不会自动运行。需要改 Wine 配置时可在宿主执行 `WINEPREFIX=~/.aisb/sandboxes/<sid>/wineprefix winecfg`（需要 `DISPLAY` 或 `xvfb-run`）。

## 安装行为

`pkg.install` / `pkg.upgrade` 对 Windows 包的路径由格式决定：

### EXE

1. 复制到 `drive_c/aisb/apps/<safe_name>/<filename>`。
2. **安装器判定**：PE 分析（`analyzers/pe.py`）或魔数扫描检测 Inno Setup（`inno setup`/`innounp`）、NSIS（`nullsoft`/`nsis`）、MSI-like（`wix`/`windows installer`）。
   - Inno：`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-`
   - 其它（NSIS 等）：`/S`
   - 在 `xvfb-run` 下执行，超时 300s。
   - 安装前后对比前缀内 `.exe` 集合（`_exe_index`），从**新增**的 exe 里挑最像主程序的作为 `entry`（`_pick_entry` 打分：排除 unins/vcredist/dotnet/setup/update/crash/redist/helper/driver/install 等名字，优先位于 `Program Files`/`AppData` 下，其次按体积从大到小）；同时记录 `created_dirs` 用于卸载。
   - 安装器跑完但没有发现新 exe：`runnable=false`，`meta.warning` 提示看 `install_log`。
3. **便携 EXE**（非安装器）：`entry` 就是它本身，`meta.portable=true`。
4. `meta.windows_path` 给出 `Z:\...` 形式的 Windows 路径，便于 `sandbox.exec` 或排查。

### MSI

复制到 `drive_c/aisb/msi/`，执行 `wine msiexec /i Z:\...\file.msi /qn /norestart`（超时 360s），同样按新增 exe 选 `entry`；卸载时 `msiexec /x` 并删除 MSI 文件。

### ZIP

安全解压到 `drive_c/aisb/apps/<safe_name>/`（`_safe_unzip` 拒绝 `..` 与绝对路径），挑主 exe。适合绿色版/便携包。

### BAT / CMD

原样保存为入口（`entry_type="batch"`），`pkg.launch` 以 `wine cmd /c <bat> [args]` 运行；适合脚本型“安装器”或自动化任务。

## 启动行为（`pkg.launch`）

- `wait` 默认按程序类型决定：**控制台程序同步等待**（受 `timeout` 与 `max_timeout` 限制），返回 `exit_code/stdout/stderr/timed_out/duration_ms/truncated/output_ref`；**GUI 程序（PE subsystem = Windows GUI）默认分离启动**，立刻返回 `pid`、`detached=true`、`gui=true`、`display`、`log`，以及提示先 `display.screenshot`。
- 需要强制等待 GUI 退出：`pkg.launch {..., wait:true, timeout:120}`（没有点击操作时 GUI 不会自己退出，通常会超时）。
- 需要分离运行控制台程序：`wait:false`。
- GUI 启动前若沙箱还没有活着的 Xvfb，会自动 `ctx.display.start(sb)` 创建（见下节）；已有则复用。
- 输出清理：`_clean_stderr` 过滤 `fixme:` 等 Wine 噪声；`_clean_wine_stdout` 过滤 `xvfb-run` 输出的 `X connection to :99 broken` 等行。完整原始日志仍在 `output_ref` / `log`。
- `pkg.launch` 的程序参数通过 `args` 透传（`pkg.launch {sandbox_id, name, args:["--name","world"]}` 或 CLI `aisb pkg launch "$WID" hello-windows -- --name world`）。

## GUI 自动化（Xvfb + 截图 + 输入）

Wine GUI 程序需要一个 X 显示；**控制台程序（`sandbox.exec` 的 `wine cmd /c`、控制台 `pkg.launch`、静默 MSI 安装）不再包 `xvfb-run`**，只有 GUI 程序、EXE 安装器/卸载器和 `wineboot -i` 使用虚拟 X 显示。`DisplayManager`（`aisb/runtimes/display.py`）为每个沙箱管理一个 **Xvfb**（standard 主机默认 1280×800×24；small 主机即 ≤2 vCPU 或 ≤4.5 GB 内存时默认 `800×600×16`；取 `config.display` 或 `display.start` 参数覆盖），显示号从 `:90` 起自动选空闲的，状态写入沙箱 `config.display`。回退用的 `xvfb-run` 使用同样的按主机预算选择的屏幕规格并追加 `-nolisten tcp`；`wine.xvfb_screen` 可显式指定（例如 `"1024x768x16"`），`wine.use_xvfb=false` 关闭 `xvfb-run` 包装。详见 [`RESOURCE_BUDGET.md`](RESOURCE_BUDGET.md)。

| 工具 | 说明 |
| --- | --- |
| `display.start` / `display.stop` / `display.status` | 启停与查询 Xvfb（可传 `width/height/depth`） |
| `display.screenshot` | `import -window root` 截全屏到 `workspace/screenshots/gui.png`（可用 `name` 改文件名），返回 `path/rel_path/size/width/height/sha256`；MCP 附带 `image/png` |
| `display.windows` | `xwininfo -root -tree` 解析顶层窗口：标题、类、几何、可见性——用来确认窗口是否出现、找按钮大致位置 |
| `display.click` | `xdotool mousemove x y click [--repeat n] button`（1 左 3 右 2 中） |
| `display.move` / `display.type` / `display.key` / `display.scroll` | 鼠标移动、输入文本、按键组合（`Return`、`ctrl+s`、`alt+F4`）、滚轮 |

推荐循环：`screenshot → 看图确定坐标 → click/type/key → screenshot 验证`。测试 `tests/test_wine_gui.py` 就是完整示例：启动 `hello-windows-gui.exe` → 轮询 `display.windows` 等到标题 `aisb demo` → 截图（经 MCP 以 image content 返回）→ 点击“确定”/按 Return 关闭。

1920 宽以上的程序或高 DPI：可在 `sandbox.create` 时传 `config: {"display": {"width": 1600, "height": 1000}}`（或 `display.start {width,height}`）。注意 `snapshot_restore` 后 `config.display` 会清空，需重新 `display.start`。

## 卸载

- 安装器：优先执行记录到的 `unins*.exe /S`（超时 120s），再删 `created_dirs` 与 `aisb/apps/<name>`。
- MSI：`msiexec /x` 后删除 MSI 文件。
- 便携 EXE / BAT / ZIP：删除 `aisb/apps/<name>` 目录。
- 所有删除只发生在前缀内；返回 `removed` 列表。

## 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| `Wine prefix initialisation failed` | 看 `details.exit_code`、`details.stderr` 与 `output_ref` 日志；确认 `wineboot` 可执行；**不要**在宿主给 Wine 设自定义 `TMPDIR`（见上文） |
| `wine: created the configuration directory` 出现在 stderr | 无害噪声，已被过滤；首次初始化会稍慢（10–30s） |
| 安装器界面卡住/超时 | 确认检测到的 `installer` 类型（`pkg.inspect` 的 `meta.installer`）；不支持的安装器可尝试 `wait:false` 手动点，或换绿色版 ZIP |
| `installer finished but no new .exe was detected` | 安装器可能装到了前缀外、失败或静默参数不被支持；读 `meta.install_log`，必要时 `wait:false` 启动安装器并用 `display.screenshot` 人工步骤 |
| GUI 程序没有窗口 | 先 `display.windows` 看是否有任何窗口；确认 `display.status` 为 running；查看 `pkg.launch` 返回的 `log`（Wine 可能缺 DLL/字体） |
| `X connection to :99 broken` 出现在输出 | 已从 stdout 过滤；若出现在日志中不影响退出码，多为 xvfb-run 收尾 |
| `package entry escapes the Wine prefix` | 包记录被篡改或安装器写到了前缀外；重新安装 |
| 32 位 exe 无法运行 | 需要宿主启用 i386 多架构（`sudo dpkg --add-architecture i386 && sudo apt-get install wine32:i386`，取决于发行版）；或优先用 64 位程序 |
| 缺少字体/中文乱码 | `sudo apt-get install fonts-wqy-zenhei fonts-wqy-microhei` 或 `winetricks` 安装字体 |
| `.NET` 程序 | Wine 的 Mono 未必够用；可在前缀里安装 `wine-mono` 或真实 .NET，或改用 QEMU 虚拟机 |
| 需要 `winetricks` | `config.json` 的 `windows.wine.winetricks` 可指向脚本路径（当前仅保留配置项，不自动调用） |

Wine 不是模拟器也不是安全沙箱：前缀里的程序以宿主用户身份运行、可访问宿主文件系统（`Z:\` 映射到宿主 `/`）。只运行可信程序；见 [`SECURITY.md`](SECURITY.md)。

## QEMU 虚拟机（可选后端）

适合必须跑真实 Windows（驱动、.NET Framework、反作弊、GUI 重度应用）但能接受人工 RDP 的场景。v0.1 只实现**生命周期**，不自动向 VM 内安装包。

```json
{
  "windows": {
    "qemu_binary": null,
    "qcow2": "/data/vms/windows11.qcow2",
    "qemu_memory_mb": 4096,
    "qemu_ssh_port": 2222,
    "rdp_port": 13389
  }
}
```

`sandbox.create {runtime:"windows", backend:"qemu"}` → `sandbox.start`：

```
qemu-system-x86_64 [-enable-kvm|-accel tcg] -m 4096 -smp 2 -snapshot \
  -drive file=<qcow2>,format=qcow2,if=virtio \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:13389-:3389 \
  -display none -vga std
```

- 返回 `pid`、`rdp: "127.0.0.1:13389"`；用任意 RDP 客户端（或 `xfreerdp`）连进去。
- `-snapshot` 模式下磁盘写入在关机后丢弃；需要持久化请改镜像或自行去掉该参数。
- `sandbox.stop` 向进程组发 SIGTERM 并清空 `qemu_pid`；`sandbox.delete` 经 `cleanup` 同样停止 VM 并释放重后端锁。
- small 主机预算生效时，Windows QEMU 属于重后端：同一 `AISB_HOME` 同时只允许一个存活实例（第二个 `sandbox.start` 返回 `E_BUSY`），默认 `-m 4096 -smp 2` 会被压到 `-m ≤ 1024 -smp ≤ 2` 并加 `nice -n 10`，实际值写入沙箱 `config.memory_mb / cores / qemu_budget` 并由 `sandbox.start` 返回；详见 [`RESOURCE_BUDGET.md`](RESOURCE_BUDGET.md)。
- `pkg.install` 在此后端返回 `E_RUNTIME_UNAVAILABLE`，提示改用 Wine 或走 RDP 手工复制；这是有意为之，避免假装安装成功。
- Windows 镜像需自备并已启用 RDP、设置好账户；aisb 不下载、不激活 Windows。
