# 部署文档（M4）

> 对应 DESIGN.md §7 部署形态。本文记录**本机实测采用的拓扑**与可复现步骤；
> 通用设计（Edge 可替换、launchd 双服务）仍以 DESIGN.md 为准，差异见"与设计的偏离"。
> 固定域名演进方案（命名隧道 + example.com，替代 quick tunnel 与 caddy 计划）
> 见 NAMED-TUNNEL.md。

## 1. 拓扑总览

```
        Gemini Web / Gemini Desktop (Cloud MCP)
                     │ HTTPS + OAuth 2.1 Bearer
        ┌────────────▼─────────────────────────────────────┐
        │ trycloudflare.com（Cloudflare 边缘，免费 quick tunnel）│
        └────────────▲─────────────────────────────────────┘
                     │ ③ cloudflared quick tunnel（systemd: dg-edge）
        ┌────────────┴─────────────┐
        │  Aliyun ECS 203.0.113.10 │   caddy 443/8443（my-mac.example.com
        │  （境外中继，已装 cloudflared）│    证书已签，安全组未放行 → 见 §5）
        └────────────▲─────────────┘
                     │ ② ssh -R 127.0.0.1:2088:127.0.0.1:7788（保活循环）
    ═══════════════ 本机 Mac ════════════════════════════════════
        ┌────────────┴─────────────┐
        │  DeviceGateway           │   launchd: io.local.devicegateway
        │  127.0.0.1:7788          │   KeepAlive + RunAtLoad（dg install-launchd）
        └──────────────────────────┘
```

数据流：Gemini → `https://<random>.trycloudflare.com/<pathSecret>/mcp` →
ECS 上 cloudflared（③）→ ECS 本地 2088 → ssh 反向隧道（②）→ 本机 7788。
本机**不需要任何入站端口**，全部走出站 ssh/https。

## 2. 两条边缘路径对比

| | A. 本机 cloudflared quick tunnel | B. ECS 中继（**当前采用**） |
|---|---|---|
| 链路 | Mac cloudflared → trycloudflare.com | Mac ssh -R → ECS cloudflared → trycloudflare.com |
| 本机依赖 | cloudflared 直连 Cloudflare edge | 仅出站 ssh |
| 本机实测 | **不可用**：fake-IP TUN 代理阻断到 Cloudflare edge 的 QUIC 与 HTTP/2（TLS handshake EOF），quick tunnel 起不来 | **可用**：境外 HTTPS 端到端已通 |
| 管理面 | 本机 launchd 一个进程 | 本机脚本 + ECS systemd 两处 |

路径 A 的失败证据（主 agent 本机实测摘录）：

```
cloudflared tunnel --url http://127.0.0.1:7788
  → 连接 Cloudflare edge 失败：fake-IP TUN 代理阻断 QUIC 与 HTTP/2，
    表现为 TLS handshake EOF，quick tunnel 无法注册。本机 quick tunnel 不可用。
```

路径 B 的成功证据（同机实测）：

```
Mac --ssh -R 127.0.0.1:2088:127.0.0.1:7788--> ECS(203.0.113.10)
    上 cloudflared quick tunnel --url http://127.0.0.1:2088 --> trycloudflare.com
  → https://<random>.trycloudflare.com/healthz                        200
  → /.well-known/oauth-authorization-server  issuer/各端点正确
  → /<pathSecret>/mcp 不带 token → 401 + WWW-Authenticate 挑战正确
```

## 3. launchd 安装（本机网关守护）

```bash
cd ~/device-gateway
uv run dg install-launchd            # 可选 --port N 覆盖端口
uv run dg status                     # 本地健康 + mount 状态
uv run dg uninstall-launchd          # bootout + 删 plist，幂等
```

`dg install-launchd` 生成 `~/Library/LaunchAgents/io.local.devicegateway.plist`
并 `launchctl bootstrap gui/<uid>` 加载，关键字段：

| 键 | 值 | 说明 |
|---|---|---|
| ProgramArguments | `<uv 绝对路径> run dg serve [--port N]` | uv 绝对路径在 install 时解析写入 |
| WorkingDirectory | 仓库目录 | `uv run` 需在项目内 |
| RunAtLoad / KeepAlive | true | 开机自启 + 崩溃拉起 |
| ThrottleInterval | 10 | 崩溃重启节流（秒） |
| StandardOut/ErrPath | `<DG_HOME>/logs/dg-server.{out,err}.log` | 日志重定向 |
| EnvironmentVariables | `DG_HOME`、`PATH`（安装时快照） | 数据目录钉死；PATH 供挂载 CLI 解析 |

- 幂等：重复 install 先 `bootout` 再 `bootstrap`；uninstall = `bootout` + 删文件。
- 故障语义（DESIGN.md §7）：网关崩溃 → launchd 拉起，detached job 不受影响；
  合盖 → 隧道断 → Gemini 报离线（预期）。
- 改了 `publicBaseUrl` 或 plist 参数后需重新 `install-launchd`（plist 是快照）。
- `dg status`：读 `/healthz` 输出本地状态；mount 状态经 MCP `tools/call
  device.info` 获取——复用 `oauth.json` 里未过期的 access token（Gemini 的，
  TTL 1h）。没有活 token 时只输出 healthz 并注明（输出里有提示）。

## 4. ECS 侧组件（203.0.113.10）

| 组件 | 端口 | 状态 | 说明 |
|---|---|---|---|
| cloudflared（systemd `dg-edge`） | 本地 2088 → 出站 443 | **在用** | 由 `scripts/edge-tunnel.sh start` 生成/更新/启动，`Restart=always` |
| sshd | 22 | **在用** | 承接 Mac 的 `ssh -R` 反向转发（默认 `GatewayPorts no`，转发只绑 ECS 本地 127.0.0.1，够用） |
| caddy | 443 / 8443 | 已配置未启用 | `my-mac.example.com` 证书已签；待安全组放行后可切固定域名（命名 ingress 替代 quick tunnel） |

日常操作（本机执行，可重复执行、幂等）：

```bash
scripts/edge-tunnel.sh start [--set-base-url]  # 确保远端 unit + 本地 ssh 保活，打印 URL
scripts/edge-tunnel.sh url                     # 只打印当前 trycloudflare URL
scripts/edge-tunnel.sh status                  # 本地隧道 + 远端 unit + URL
scripts/edge-tunnel.sh stop                    # 只停本地 ssh（远端 unit 保留）
```

依赖：到 ECS 的免密 ssh key、ECS 上已装 cloudflared（脚本不安装，只生成 unit）。
`--set-base-url` 把 URL 写进 `<DG_HOME>/config.jsonc` 的 `publicBaseUrl`，并在
launchd 任务已加载时 `launchctl kickstart -k` 重启本机 dg。

## 5. 已知限制

1. **阿里云安全组只放行 22**：ECS 的 443/8443 公网直连不通，caddy 固定域名路径
   暂时不可用；需人工在控制台放行后才能切 `my-mac.example.com`。
2. **quick tunnel URL 漂移**：`dg-edge` 每次重启换新 `https://<random>.trycloudflare.com`，
   需重跑 `edge-tunnel.sh start --set-base-url` 同步 `publicBaseUrl`，并在 Gemini
   删除连接器重新添加（OAuth 按 origin）。
3. **Cloudflare free tier 无 SLA**：quick tunnel 是尽力而为的验证通道，限速/瞬断
   都可能；正式方案是安全组放行后走 caddy + 命名 tunnel 绑固定域名。
4. **`dg status` 的 mount 状态依赖活 token**：access token TTL 1h，距上次 Gemini
   刷新超过 1h 时 status 只输出 healthz（输出中已注明）。

## 6. 与 DESIGN.md §7 的偏离

- 单 plist `io.local.devicegateway`（原设计 `com.device-gateway.{server,tunnel}`
  双 plist）：本机隧道不是常驻 launchd 任务，而是 `scripts/edge-tunnel.sh`
  驱动的"远端 systemd + 本地 ssh 保活循环"，因为隧道本体跑在 ECS 上。
- 其余（KeepAlive、日志进 DG_HOME/logs、Edge 可替换、publicBaseUrl 同步）不变。
