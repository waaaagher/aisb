# 联网组件与 Linux 云主机适配（v0.3.0）

`aisb` 自身运行在 Linux 云主机上，可以直接使用云主机的出站网络；受控沙箱（尤其是 Android Emulator guest、容器内进程、只认代理环境变量的程序）需要一个明确的联网通道。v0.3.0 的所有网络能力都只依赖 Python 标准库，不引入第三方包。

## 1. 主机资源探测（cgroup 感知）

`aisb/core/hostinfo.py` 区分“物理机/云主机总量”和“本进程可用配额”：

- 内存：`min(/proc/meminfo MemTotal, cgroup v2 memory.max / v1 memory.limit_in_bytes)`；
- CPU：`os.sched_getaffinity` 与 cgroup `cpu.max` / `cfs_quota_us` 取交集；
- 环境：容器运行时（docker / podman / kubepods / containerd / lxc）、DMI 厂商与机型、`/dev/kvm`、binder 设备、Docker socket。

对应入口：`system.host` 工具，以及 `system.doctor` 返回的 `host.resources`。Android Emulator 的 guest 内存和 vCPU 自动值即由此计算。

## 2. 本地宿主代理（`net.proxy_start` / `net.proxy_stop` / `net.status`）

- 绑定：默认 `127.0.0.1`，端口默认 `0`（随机空闲端口），可通过配置 `network.proxy_bind / network.proxy_port` 固定。
- 协议：普通 HTTP 代理请求（`GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS`，绝对 URI 或带 `Host` 头）与 `CONNECT host:port` TCP 隧道（仅转发，不做 TLS 中间人）。
- 策略：`allow_hosts` 为后缀白名单（如 `example.com` 匹配 `api.example.com`，`*.example.com` 等价）；`block_private=true`（默认）时解析目标 IP，只要落入回环/私网/链路本地/保留/组播即返回 403，解析失败同样 fail-closed。`allow_hosts` 为空表示“任意公网主机”。
- 统计：`stats.requests / tunnels / denied / errors / bytes_out / bytes_in`。

## 3. 沙箱如何走宿主代理

```bash
# 1) 启动代理（记录返回的 url / env）
# net.proxy_start → {"url": "http://127.0.0.1:xxxxx", "env": {"HTTP_PROXY": "...", ...}}

# 2) 单条命令注入代理环境变量（未启动会自动拉起）
# sandbox.exec(..., proxy=true)

# 3) Android Emulator：代理运行中时自动追加 -http-proxy <url>
#    （android.emulator_use_proxy=false 可关闭）
```

`NO_PROXY` 默认包含 `localhost,127.0.0.1,::1,10.0.2.2`，避免本地回环流量绕进代理被策略拦截。

## 4. `net.fetch`：云主机侧抓取

`net.fetch` 由云主机进程直接发起请求（遵循云主机自身的 `HTTP_PROXY/HTTPS_PROXY` 等环境变量），适合：

- 沙箱无法直连外网时，由宿主代取网页/接口；
- 访问部署在同一台 Linux 云主机上的本地服务（需要 `allow_private=true`）。

参数：`url`、`method`、`headers`、`body`/`body_b64`、`timeout`、`max_bytes`、`allow_private`。返回：`ok`、`status`、`headers`、`content_type`、`text` 或 `body_b64`、`bytes`、`truncated`、`elapsed_ms`、`final_url`。非 2xx 不抛异常，返回 `ok=false` 与响应体；重定向逐跳重新做私网校验；拒绝 `file://` 等非 HTTP(S) 协议。

## 5. 各运行时访问 Linux 云主机服务

| 运行时 | 访问宿主服务的方式 |
| --- | --- |
| `linux/native`、`linux/rootfs`、`windows/wine` | 共享宿主网络栈，直接访问 `127.0.0.1:<port>` |
| `android/emulator` | guest 内用 `10.0.2.2:<port>` 访问宿主回环，`10.0.2.3` 为宿主 DNS |
| `android/adb`（真机/外接模拟器） | `adb reverse tcp:<port> tcp:<port>` 或使用云主机内网 IP |
| Docker 内沙箱 | 宿主内网 IP 或 `host.docker.internal`（视 Docker 配置） |

`net.status` 会在 `endpoints` 中同时返回这些提示与主机名。

## 6. 配置项（`~/.aisb/config.json` 的 `network` 段）

```json
{
  "network": {
    "proxy_bind": "127.0.0.1",
    "proxy_port": 0,
    "proxy_allow_hosts": [],
    "proxy_block_private": true,
    "fetch_allow_private": false,
    "fetch_max_bytes": 1048576
  }
}
```

## 7. 安全边界（诚实版）

- 代理只提供“主机网络出口”的受控转发，不是完整的出站防火墙：未设 `allow_hosts` 时允许任意公网主机，且不检查 TLS 内容（CONNECT 为透明隧道）。
- 默认拦截私网仅基于连接时 DNS 解析结果，不能防御 DNS rebinding 的全部变体；高安全场景请同时配置 `allow_hosts` 白名单。
- 不提供 SOCKS、代理认证、上游代理链（`proxy_start` 的转发直接出网，不读取 `HTTP_PROXY`）、WebSocket/gRPC 升级转发。
- `sandbox.exec(proxy=true)` 只是注入环境变量；不读取代理变量的程序不会经过代理。
