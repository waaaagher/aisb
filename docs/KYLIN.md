# 银河麒麟运行时（Kylin / openKylin）

`kylin` 运行时面向**银河麒麟桌面/服务器版与 openKylin**。麒麟是标准 Linux 用户态（glibc、systemd；桌面版/部分版本用 dpkg，服务器版与 openKylin 用 RPM），没有独立的 hypervisor 需要重写，所以 aisb 用三种**真实**后端承载它，而不是做一个“假麒麟”壳子：

| 后端 | 前置条件 | 真实执行 | 说明 |
| --- | --- | --- | --- |
| `rootfs` | 一份麒麟/openKylin rootfs 目录（`/bin/sh` + glibc + 系统库，可用 debootstrap/rpm 镜像解包或 `scripts/make_rootfs.sh` 思路制作） | ✅ | `chroot` 进该 rootfs：guest 用户态就是麒麟本身（`/etc/os-release`、`/etc/kylin-release`、UKUI 依赖的库都在），RPM 直接解到 rootfs 里 |
| `native` | Linux 主机（默认后端） | ✅ | 麒麟构建的 ELF / RPM 里的二进制直接在宿主 Linux 用户态运行（Ubuntu 22.04 glibc 2.35 可跑大多数麒麟 V10 SP1 用户态程序；不含麒麟内核模块与 UKUI 桌面） |
| `lite` | 无 | ❌（仅暂存+分析） | 暂存 + 静态分析（RPM/DEB/ELF 元数据），`runnable=false` 并给出 `hint` |

`auto` 即默认后端为 `native`（任何 POSIX Linux 主机可用）。需要“真正在麒麟用户态里跑”时显式 `--backend rootfs --rootfs /path/to/kylin-rootfs`。

> **能力边界（诚实声明）**：aisb 的 `kylin` 运行时是**用户态层面的麒麟兼容与执行**，不是完整麒麟操作系统虚拟机：不包含麒麟内核补丁、KYSEC 安全模块、UKUI 桌面（无 GUI 时可执行命令行/服务型程序，GUI 程序需宿主有 Xvfb/显示）。`rootfs` 后端探测到 `/etc/os-release`、`/etc/kylin-release`、`/etc/openkylin-release`、`/etc/kylin-version` 里的 `Kylin / openKylin / NeoKylin / 麒麟` 标记时，会把识别到的 `PRETTY_NAME` 记进沙箱 `config.rootfs_os`，否则记为 `not-kylin`（提醒你这份 rootfs 不是麒麟）。

## 查看状态与创建

```bash
aisb doctor                                   # runtimes.kylin.backends
aisb sb create --runtime kylin                # native（默认）
aisb sb create --runtime kylin --backend lite # 只暂存分析
aisb sb create --runtime kylin --backend rootfs --rootfs /data/kylin-v10-rootfs
```

配置（`~/.aisb/config.json`）：

```json
{
  "kylin": { "rootfs": "/data/kylin-v10-rootfs" },
  "policy": { "allowed_runtimes": ["linux", "windows", "android", "kylin", "harmony"],
              "allowed_package_formats": ["rpm", "deb", "elf", "appimage", "tar.gz", "tar.xz", "zip", "sh", "apk", "hap", "exe", "msi"] }
}
```

## 包格式与纯 Python RPM 解析

`kylin` 接受 `rpm`、`deb`、`elf`、`appimage`、`tar.gz`、`tar.xz`、`zip`、`sh`。其中 **RPM 不需要 `rpm` / `rpm2cpio` 命令**：`aisb/packages/analyzers/rpm.py` 直接解析 RPM lead → signature header → main header（tags：NAME/VERSION/RELEASE/ARCH/SUMMARY/LICENSE/SIZE/BASENAMES/DIRNAMES/DIRINDEXES/FILEMODES/PAYLOADCOMPRESSOR…）→ cpio(newc) payload，支持 `gzip`、`xz`、`zstd`（zstd 需 `zstd` 命令或 Python `zstandard` 模块）。

`pkg.install` / `pkg.inspect` 的 `meta`：

- `format="rpm"`、`name`、`version`（`version-release`）、`arch`、`license`、`summary`、`sourcerpm`、`payload_compressor`
- `files[]`（`/usr/bin/…` 路径 + 八进制 mode）、`entry`（自动挑出的可执行入口，优先 `/usr/bin`、`/bin`、`/usr/sbin`、`/usr/local/bin` 下的可执行文件）

安装行为：

- `native`：解包到 `<sandbox>/root/`，`entry` 记录为 `/usr/bin/xxx`，`pkg.launch` 执行 `<sandbox>/root/usr/bin/xxx`（可带 `args`），`sandbox.exec` 与工作区绑定仍由 `native` 命名空间隔离提供；
- `rootfs`：解包到 rootfs 根（文件直接落到 `/usr/bin/…`），`pkg.launch` 在 chroot 内按 `entry` 执行；
- `uninstall` 按安装时记录的已解包文件列表逐个删除；`upgrade` / `rollback` 由包管理器统一处理；
- 解包器拒绝 `..` 路径穿越与符号链接逃逸，单包解包体积上限 2 GiB。

> 说明：aisb 是应用沙箱，不是系统包管理器：RPM 只**解包落盘**，不执行 `%post` 脚本、不写 RPM 数据库、不做依赖求解。需要完整依赖的麒麟系统组件，请把它们预先装进 rootfs 再挂给 `rootfs` 后端。

## 什么时候用哪种后端

- 只想跑一个麒麟上编译的命令行工具 / 服务：`native`，最快。
- 程序依赖麒麟特有的库路径、glibc 版本或 `/etc/kylin-release` 检测：`rootfs`。
- 只在 CI 里检查 RPM 元数据、入口、文件清单、演练升级回滚：`lite`。
- 需要麒麟桌面 GUI：把该 rootfs 配好 X11 库后自行起 Xvfb；aisb 不内置麒麟桌面镜像。

## 常见问题

- `rootfs backend requires config.rootfs`：传 `--rootfs` 或在配置里写 `kylin.rootfs`；rootfs 必须含 `/bin/sh`。
- `rpm extract failed: zstd payload`：装 `zstd`（`apt-get install zstd` 或 pip `zstandard`），或换 gzip/xz 压缩的包。
- `native` 运行麒麟二进制报 `GLIBC_2.xx not found`：宿主 glibc 比二进制旧，改用 `rootfs` 后端（把麒麟的 glibc 带进 chroot）。
- `rootfs_os = not-kylin`：这份 rootfs 的 `/etc/os-release` 没有麒麟标记，确认你拿的是麒麟/openKylin 的 rootfs。
- 没有 root 权限时能否用 `rootfs`：需要非特权用户命名空间（`unshare -Urmp` 可用）；否则用 `native` / `lite`。
