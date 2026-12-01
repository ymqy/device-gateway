# DeviceGateway 设计文档

> 状态：v1.0 定稿（2026-12-01）。本文是实现的唯一依据，改动需先改本文。

## 1. 目标

让 Gemini（网页版与 macOS 桌面客户端的 Connectors → Custom → Cloud MCP）通过一个
HTTPS MCP 端点控制一台 Mac：shell、文件、GUI（cua-driver）、本机编码 agent
（opencode / claude / codex）、Skill、以及声明式挂载的任意本地 MCP server。

**产品语义：一台设备 = 一个自定义应用 = 一个 MCP 端点。** 应用即设备，能力全部
从同一端点的 `tools/list` 暴露。

## 2. 非目标

- 不做多用户/多租户（单 owner）
- 不做 Web UI 管理面板（v1 用配置文件 + CLI）
- 不内置 agent 循环（agent 工作全部委托给本机 CLI）
- 不依赖 DevSpace / OpenClaw 等 harness 本体（仅参考其交互设计）

## 3. 总体架构

```
                 Gemini Web / Gemini Desktop (Cloud MCP)
                        │ HTTPS + OAuth 2.1 Bearer
               ┌────────┴─────────┐
               │  Edge（可替换）    │  cloudflared → https://<host>/<secret>/mcp
               └────────┬─────────┘   （Tailscale Funnel / frp / nginx 均可替换）
   ═════════════════ 本机（每台 Mac 相同）═════════════════
               ┌────────┴───────────────────────────────┐
               │ DeviceGateway（单进程，MCP Server）       │
               │                                        │
               │ auth     OAuth 2.1 + DCR + revoke       │
               │          + Owner 审批页（本地浏览器）      │
               │ registry 工具合并·前缀·白名单·注解         │
               │ policy   shell 策略引擎（拒绝表/rm→trash） │
               │ audit    JSONL 全量调用日志               │
               │ jobs     SQLite 作业存储（进程 detached）  │
               └─┬────┬────┬────┬────┬──────────────────┘
                 │    │    │    │    │
        [native providers]     [mounted providers]
        shell  fs  jobs  skills  任意 stdio MCP（长驻子进程）
        （内置实现）              首个挂载：cua-driver → gui.*
```

核心决策：**DeviceGateway 对 Gemini 是 MCP Server，对本机一切能力是 MCP Client /
进程编排者。** 能力分两类：

1. **native provider**（内置实现）：shell、fs、jobs、skills。必须受 policy 管辖，
   且社区无可靠聚合件。
2. **mounted provider**（声明式挂载）：配置声明 stdio MCP server，网关以 MCP
   client 长驻连接、拉取工具表、按白名单展开进统一工具面。这是"支持电脑上的
   MCP"的通用机制，不为 cua-driver 特判。

## 4. 工具面（预算 ≤ 30 个，描述一律英文）

| 工具 | 说明 | 关键注解 |
|---|---|---|
| `device.info` | 设备名/系统/uptime/磁盘/挂载的 MCP 列表 | 只读 |
| `shell.exec` | 同步执行，默认 60s 超时，返回 stdout/stderr/exit | `destructiveHint=true` |
| `fs.read` / `fs.write` / `fs.list` / `fs.search` | 限定 allowed roots | write 带 hint |
| `job.start` | 异步起 agent（agent, prompt, cwd?, skill?），返回 job_id | `destructiveHint=true` |
| `job.status` | 状态 + 增量输出 + `next_check_seconds` | 只读 |
| `job.output` | 按 cursor 增量拉全量输出 | 只读 |
| `job.cancel` | 取消作业 | hint |
| `skill.list` | 扫描 skills 目录，返回 name/description | 只读 |
| `skill.run` | = job.start 注入 SKILL.md 的糖 | hint |
| `gui.*` | 挂载 server 展开子集（cua-driver 白名单 ~12 个） | 按源 server |

挂载工具命名：`<mount_prefix>.<original_tool>`，如 `gui.list_windows`。

## 5. 关键流程

### 5.1 OAuth（Gemini 主路径：DCR）

1. Gemini 添加 `https://<host>/<secret>/mcp` → 网关 401 + WWW-Authenticate 指向
   受保护资源元数据 → Google 走 DCR 注册 client → 弹浏览器授权页。
2. 授权页要求输入 **Owner 密码**（`~/.device-gateway/auth.json`，init 生成）。
   密码正确才发 code → token。
3. 实现 access token（短期）+ refresh token + **revocation endpoint**（Google
   Linked apps 解绑会调用）。
4. 兜底：若 DCR 异常，Gemini "Advanced settings" 支持手填 client_id/secret；
   网关提供 `dg client create` 手工建 client。

### 5.2 Agent 作业（绕开网页工具超时）

```
job.start → spawn detached 子进程（不随网关/隧道重启而死）
          → 输出落盘 jobs/logs/<id>.log，SQLite 记状态
job.status → {state, exit_code?, new_output(增量), next_check_seconds}
```

- `next_check_seconds` 引导 Gemini 轮询节奏（running 时建议 15-30s）。
- 输出带 cursor 增量返回，单次返回截断（默认 8KB），全文给 log 路径。
- 并发上限（默认 2），超限返回 queued 状态与原因。

### 5.3 挂载转发

- 挂载的 stdio server **启动时长驻、全设备共享一个会话**（绝不 per-request
  spawn——GUI 会话状态会丢）。
- 网关只做白名单过滤与调用转发，不解释语义；server 崩溃自动重启（退避），
  重启期间其工具返回明确错误。

### 5.4 暗路径

`pathSecret`（配置项）作为 URL 前缀：`/<secret>/mcp`。OAuth 之外再加一层
"URL 不是秘密的补充"。Edge 层换隧道不影响该设计。

### 5.4.1 截图链接路由（shots）

`GET /<secret>/shots/<name>`：免 OAuth 只读 `~/.device-gateway/shots/` 下的
扁平图片文件（png/jpg，仅文件名、无子目录、无穿越），用于把截图变成可点开的
HTTP 链接——部分 MCP 桥接（Gemini）会丢弃工具结果里的 image 块，链接是唯一
能让"人点开看图"的通道。能力即 URL：暗路径 + 不可猜测的文件名；7 天保留，
请求时顺带清扫。agent 侧约定写在 MCP instructions 里：`gui.*` 的
`screenshot_out_file` 指向该目录，再引用 `<端点同源>/shots/<name>`。

## 6. 安全分层（防乱删文件）

| 层 | 机制 |
|---|---|
| 1 | 平台：Gemini 对写操作强制弹确认（网关用 `destructiveHint` 标注） |
| 2 | policy：`rm` 自动重写为 `trash`（进回收站）；拒绝表（sudo/dd/mkfs/diskutil/`git clean -fdx`/覆盖重定向等）返回拒绝原因而非静默失败 |
| 3 | fs.* 写限 allowed roots；越界拒绝并提示 |
| 4 | audit JSONL：时间/工具/参数摘要/结果码/耗时；shell 命令默认只记条数与退出码，`logging.shellCommands=true` 才记全文（防泄密） |
| 5 | Owner 密码审批 + token 撤销 + 暗路径 |

## 7. 部署形态

每台 Mac 相同，launchd 双服务（互相独立、可单独替换）：

```
com.device-gateway.server  → 127.0.0.1:7788（uv 管理的 venv）
com.device-gateway.tunnel  → cloudflared ingress → 7788
```

- 配置：`~/.device-gateway/config.jsonc`；数据：`~/.device-gateway/{auth.json,
  jobs.db, audit/, jobs/logs/}`
- 故障语义：MacBook 合盖 → 隧道 503 → Gemini 报设备离线（预期行为）；网关崩溃
  → launchd 拉起，detached job 不受影响。
- Edge 可替换：网关只依赖 `publicBaseUrl` 配置 + 本地端口，cloudflared /
  Tailscale Funnel / frp 均可，切换只需改 publicBaseUrl 并在 Gemini 重连一次。
- **M4 实现注记（2026-12-01）**：实际落地为双 plist `io.local.devicegateway`
  （server）+ `io.local.dg-tunnel`（cloudflared 命名隧道，本机直跑，固定域名
  `my-mac.example.com`）。曾短暂采用 ECS 中继 quick tunnel（当时路由器透明
  代理阻断 cloudflared 长连接），路由器加 `argotunnel.com`/7844 直连规则后退役。
  详见 docs/DEPLOYMENT.md。

## 8. 技术选型

- **Python 3.12 + FastMCP**（`mcp` SDK）：Streamable HTTP server、OAuth+DCR、
  stdio client 全部官方支持。
- uv 管理依赖与 Python 版本；SQLite 存 job；`trash` CLI（brew）做删除重写。
- 参考实现（不依赖）：DevSpace 的审批页/审计交互、supergateway 的进程管理。

## 9. 风险与对策

| 风险 | 对策 |
|---|---|
| Gemini 对 DCR 细节兼容性 | 用 Gemini Developer Mode 校验；兜底手填凭证 |
| cua-driver 工具过多撑爆上下文 | 白名单默认 ~12 个核心工具，其余配置开启 |
| 长任务被 Google 侧超时截断 | 协议层异步 job 化（§5.2），工具本身秒回 |
| shell 不沙箱误删 | §6 分层；v1 接受 shell 以用户权限执行（文档明示） |
