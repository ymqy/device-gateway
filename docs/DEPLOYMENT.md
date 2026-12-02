# 部署（M4）

> 对应 DESIGN.md §7。当前形态：**设备本机命名隧道（Cloudflare named tunnel）+
> launchd 双服务**，固定域名 `my-mac.example.com`。
> 历史演进（quick tunnel → ECS 中继 → 命名隧道，及各方案否决理由）见 git 历史，
> 2026-12-01 起 ECS 中继与 quick tunnel 已全部退役删除。

## 1. 拓扑

```
     Gemini Web / Desktop (Cloud MCP)
                  │ HTTPS + OAuth 2.1 Bearer
     https://my-mac.example.com/<pathSecret>/mcp
                  │
     ┌────────────▼──────────────────────────────────┐
     │ Cloudflare 命名隧道 `my-mac`（proxied DNS） │
     └────────────▲──────────────────────────────────┘
                  │ cloudflared 出站长连接（QUIC 优先）
     ┌────────────┴──────────────────────────────────┐
     │ 本机 Mac                                      │
     │  cloudflared   launchd: io.local.dg-tunnel │ → ~/.cloudflared/config.yml
     │  DeviceGateway launchd: io.local.devicegateway
     │              127.0.0.1:7788                    │
     └───────────────────────────────────────────────┘
```

本机无需任何入站端口；URL 固定不漂移，Gemini 连接器只在换域名时重挂。

## 2. 命名规则（多设备）

一台设备 = 一个子域 = 一条命名隧道 = 一个 Gemini 连接器，设备间零依赖。

| 层 | 规则 | 本机示例 |
|---|---|---|
| 域名 | `<device>.example.com` | `my-mac.example.com` |
| Gemini 连接器 | `My <设备>` | `My Mac` |
| 网关 `deviceName` | `<device>` | `my-mac` |

新设备接入清单：`cloudflared tunnel create <名>` → `route dns
<device>.example.com` → 本机 `~/.cloudflared/config.yml`（ingress 指向
`http://127.0.0.1:7788`，兜底 404）+ 同款 dg-tunnel plist → 网关配置
`publicBaseUrl` → Gemini「关联应用 → + 自定义」挂
`https://<device>.example.com/<pathSecret>/mcp`。

改名成本（已评估）：Cloudflare DNS 换记录 + ingress 一行 + `publicBaseUrl`
一字段 + Gemini 重挂（唯一人工步骤，约 1 分钟）；pathSecret/jobs/audit 均不
依赖主机名。

## 3. Cloudflare 资产（本机）

| 资产 | 位置/值 |
|---|---|
| 命名隧道 | `my-mac`（id `<tunnel-id>`） |
| 连接 token | `~/.cloudflared/my-mac.token`（0600）。**留底副本**：隧道经 Cloudflare API 直建（免 `tunnel login` 浏览器授权），token 取自 API 响应手工落盘；运行时 cloudflared **不读此文件**，token 由 dg-tunnel plist 的 `TUNNEL_TOKEN` 环境变量注入（重装 plist 时从这里取） |
| ingress | `~/.cloudflared/config.yml`：`my-mac.example.com → http://127.0.0.1:7788`，兜底 `http_status:404` |
| DNS | `my-mac` CNAME → `<id>.cfargotunnel.com`（proxied，zone `example.com`） |
| 管理 | Cloudflare API Token（`CLOUDFLARE_API_TOKEN`/`CLOUDFLARE_ACCOUNT_ID`）；隧道可全 API 管理，无需 `tunnel login` |

**安全等级**：zone 当前 `security_level=medium`。API Token 无 Filters/Rules
权限，`*.example.com` 的 Configuration Rule（Security Level =
Essentially Off + Bot Fight Mode = Off，修 Google 抓取端 403）需面板手动加，
待 SMOKE 决定性用例（Gemini 抓 shots 链接读盲测 token）验证后决定。
真实防线是暗路径 + OAuth + Owner 密码审批，shots 为能力 URL。

## 4. launchd 双服务

| 服务 | Label | 来源 |
|---|---|---|
| 网关 | `io.local.devicegateway` | `dg install-launchd` 生成（幂等：先 bootout 再 bootstrap） |
| 隧道 | `io.local.dg-tunnel` | 手工维护 plist（仓库有参数化模板 `deploy/io.local.dg-tunnel.plist.template` 或用 `launchd.render_tunnel_plist_xml`，替换占位符后安装；`cloudflared tunnel --config ~/.cloudflared/config.yml run`，KeepAlive + ThrottleInterval 10） |

网关 plist 关键字段（`dg install-launchd`）：

| 键 | 值 |
|---|---|
| ProgramArguments | `~/Applications/DeviceGateway.app/Contents/MacOS/DeviceGateway <.venv/bin/dg> serve [--port N]`（WorkingDirectory=仓库） |
| AssociatedBundleIdentifiers | `["io.local.devicegateway"]`（TCC 权限独立归属 `DeviceGateway.app`） |
| RunAtLoad / KeepAlive | true（开机自启 + 崩溃拉起） |
| StandardOut/ErrPath | `<DG_HOME>/logs/dg-server.{out,err}.log`（隧道日志为 `dg-tunnel.*`） |
| EnvironmentVariables | `DG_HOME`、`PATH`（安装时快照） |

```bash
uv run dg install-launchd / uninstall-launchd / status / doctor / set-password
launchctl kickstart -k gui/1000/io.local.devicegateway   # 改配置后重启网关
launchctl kickstart -k gui/1000/io.local.dg-tunnel        # 重启隧道
```

故障语义（DESIGN.md §7）：网关崩溃 → launchd 拉起，detached job 不受影响；
合盖 → 隧道断 → Gemini 报离线（预期）。`dg status` 直接走本机回环
`/<pathSecret>/status`（非回环与代理头请求一律 403），无需依赖活 OAuth token。

## 5. 本机运行时文件清单

| 路径 | 内容 | 生命周期 |
|---|---|---|
| `~/.device-gateway/config.jsonc` | 唯一配置（port/pathSecret/publicBaseUrl/roots/mounts…） | 手工维护 |
| `~/.device-gateway/config.schema.json` | JSON Schema（编辑器校验 `config.jsonc`） | `dg init` 生成 |
| `~/.device-gateway/auth.json` | Owner 密码加盐 `scrypt` 哈希（`0600`） | `dg init` 生成、`dg set-password` 改密（启动自动升级明文旧版） |
| `~/.device-gateway/gateway.db` | 统一 SQLite WAL 库（OAuth 客户端/token + 作业状态机，`0600`） | 网关自管（旧 `oauth.json`/`jobs.db` 启动自动迁移为 `.migrated`） |
| `~/.device-gateway/jobs/logs/` | 作业输出日志（保留最近 200 条终态作业） | 网关自管 |
| `~/.device-gateway/audit/YYYY-MM-DD.jsonl` | 工具调用审计，按天一个文件（保留 30 天） | 网关自管 |
| `~/.device-gateway/shots/` | shots 路由服务的截图 | 请求时清扫 >7 天 |
| `~/.device-gateway/libexec/rm` | `shell.exec` PATH 前置 `rm -> trash` shim | 网关自管 |
| `~/.device-gateway/logs/dg-server.{out,err}.log` | 网关 launchd 日志 | launchd 重定向 |
| `~/.device-gateway/logs/dg-tunnel.{out,err}.log` | 隧道 launchd 日志 | launchd 重定向 |
| `~/.cloudflared/config.yml` | 隧道 ingress（hostname → 127.0.0.1:7788） | 手工维护 |
| `~/.cloudflared/my-mac.token` | 隧道连接 token（0600，已写入 plist） | Cloudflare 创建隧道时下载 |
| `~/Applications/DeviceGateway.app` | 签名薄壳 `.app`（直调 `.venv/bin/dg`，隔离 `uv` 的 TCC 权限） | `dg install-launchd` 幂等生成 |
| `~/Library/LaunchAgents/io.local.devicegateway.plist` | 网关服务定义 | `dg install-launchd` 生成 |
| `~/Library/LaunchAgents/io.local.dg-tunnel.plist` | 隧道服务定义（含 TUNNEL_TOKEN） | 手工维护 |
| `~/device-gateway` | 代码仓库（launchd WorkingDirectory） | git |

除上表外本机无其他 DeviceGateway 运行时文件（ECS 中继时代的
`edge-tunnel.pid`、`edge-tunnel.log`、`~/bin/dg-ocr`、`/etc/hosts` 临时条目均已
删除）。卸载 = 两个 `uninstall-launchd`/`bootout` + 删 plist，数据目录按需保留。

## 6. 网络前提（路由器）

家庭路由器透明代理必须对 **`argotunnel.com`（含 `*.v2.argotunnel.com`）与目的
端口 7844（TCP+UDP）放行直连**，否则 cloudflared 注册不上 Cloudflare edge。
故障特征：QUIC timeout / `TLS handshake with edge error: EOF`、公网
`/healthz` 返回 530（Cloudflare 1033 connector not running）、DNS 被劫持成
fake-IP（198.18.0.0/15）。2026-12-01 已在路由器加绕过规则；当年排查证据见
git 历史与 SMOKE 执行记录。

## 7. 已知限制

1. Cloudflare free 无 SLA（尽力而为）。
2. 合盖即离线（预期语义）。

## 8. 与 DESIGN.md §7 的偏离

- plist 命名 `io.local.*`（原设计 `com.device-gateway.*`）。
- 隧道 plist 不由 `dg` 生成（cloudflared 配置在 `~/.cloudflared/`，与网关
  仓库解耦）；Edge 可替换性不变——网关只依赖 `publicBaseUrl` + 本地端口。
