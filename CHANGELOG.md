# Changelog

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
