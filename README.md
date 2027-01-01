# DeviceGateway

将单台或多台设备（macOS 与 Linux）通过**统一单域名 Hub 或独立端点**暴露为无状态 MCP 服务（OAuth 2.1 + DCR + PKCE），统一提供受策略保护的 Shell、外科手术级文件读写与 Apple Vision OCR、本地编码 Agent 异步编排、AST 沙箱可恢复工作流、桌面操控挂载（`LCU`）、多机零信任反向接入（`dg join`）以及本机与远端通用的 Web 控制台。

- 架构与部署文档：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 生态调研与演进路线图：[docs/ROADMAP.md](docs/ROADMAP.md)

## 快速上手（安装 · 配置 · 运行三步解耦）

### 场景 A：统一域名 Hub 节点（或单机独立节点）

```bash
# 1. 安装：只装命令行程序，不改配置、不起服务（支持 mise pipx 后端或 uv tool）
mise use -g "pipx:ymqy/device-gateway@latest"

# 2. 配置：生成 ~/.config/device-gateway 配置与密码（加 --domain 一并生成 0600 隧道配置）
dg init --domain dg.example.com

# 3. 运行：拉起常驻守护服务与公网隧道（macOS launchd 或 Linux systemd --user）
dg up
```

### 场景 B：横向扩展新机器（免装隧道、免配新子域名，反向接入统一 Hub）

```bash
# 1. 在常驻 Hub 节点签发单次接入码（可指定初始档位 read_only、normal 或 locked）
dg node token --name mbp-work --mode read_only

# 2. 在新机器执行反向注册（可带 --max-mode 锁定本机最高权限上限，仅写配置不起进程）
dg join https://dg.example.com/<pathSecret> --name mbp-work --token <CODE> --max-mode normal

# 3. 在新机器启动出站常驻工作节点（纯出站 WebSocket 长连接，本机零入站端口、无需 cloudflared）
dg up
```

接入客户端时支持两种零信任隔离形态：
- **单机物理隔离端点**：`https://dg.example.com/<pathSecret>/nodes/<node>/mcp`（仅暴露并路由至该节点，其余设备物理不可见）。
- **总入口按令牌最小授权**：`https://dg.example.com/<pathSecret>/mcp`（OAuth `/approve` 审批页默认全部禁止，仅机主显式勾选的设备与读写档位绑定至该令牌）。

## CLI 命令一览

| 命令 | 说明 |
| :--- | :--- |
| `dg init [--domain HOST] [--dev]` | 初始化 `~/.config/device-gateway` 配置与 Owner 密码（传 `--domain` 一并生成 `0600` 隧道配置，不启动服务） |
| `dg join <HUB_URL> --name <NODE>` | 使用单次接入码向统一域名 Hub 注册当前机器（支持 `--max-mode` 锁定本地权限上限，仅写配置不启动服务） |
| `dg leave` | 移除本机配置中的 Hub 反向接入块，切回单机独立运行模式 |
| `dg up` | 安装并启动常驻守护服务（macOS `launchd` 或 Linux `systemd --user`；已接入 Hub 的节点自动免隧道运行） |
| `dg down` | 停止运行中的后台常驻服务（保留配置与审计库） |
| `dg restart` | 热重启运行中的常驻服务 |
| `dg uninstall [--remove-app]` | 卸载后台服务定义（macOS 可选将无头 `DeviceGateway.app` 移入废纸篓） |
| `dg node list [--json]` | 在 Hub 查看全部已注册节点的在线状态、三层权限档位、活跃租约与单机隔离端点 |
| `dg node token --name <NODE>` | 在 Hub 签发一次性短时节点接入码（支持 `--mode` 与 `--ttl`） |
| `dg node mode <NODE> <MODE>` | 即时切换节点在 Hub 侧的常态档位（`locked`、`read_only`、`normal`） |
| `dg node unlock <NODE> [--ttl 15m]` | 为锁定或只读节点授予限时解锁租约（到期自动回退常态档位，传 `--revoke` 立即收回） |
| `dg node lock <NODE>` | 立即锁定指定节点并清除活跃租约 |
| `dg node remove <NODE>` | 从 Hub 移除已注册的工作节点 |
| `dg tls issue --domain <HOST> --token-file <PATH>` | 通过内置 ACME DNS-01（Cloudflare）签发或续期 Tailscale 内网控制台证书，并开启公私双平面隔离 |
| `dg tls status` | 查看内网控制台 TLS 证书剩余有效期与访问边界配置 |
| `dg open [--home] [--copy-url]` | 本机签发单次短时解锁票据并直接打开 Web 控制台（或打开 `DG_HOME`、复制 MCP 地址） |
| `dg pair [--ttl 90] [--copy]` | 签发一次性短时配对码，供跨设备在审批页与控制台免输长密码登录 |
| `dg mode [normal\|read_only\|paused]` | 查询或即时切换本机全局安全档位（正常模式、全局只读、紧急暂停） |
| `dg status [--public] [--json]` | 查看网关运行态、安全档位、公网隧道真实健康态（内建边缘探测与自愈计数）、Hub 连接态或在线节点列表、挂载状态与后台作业 |
| `dg doctor [--grant] [--open PANE]` | 自检运行环境；macOS 下 `--grant` 触发 `DeviceGateway.app` TCC 授权弹窗，`--open` 打开隐私设置面板 |
| `dg logs [-f] [--tunnel] [--all] [-n N]` | 查看或实时追踪网关与隧道日志 |
| `dg undo [SNAPSHOT_ID] [--path P] [--list] [--diff]` | 列出写前快照、预览行级 Unified Diff 或一键还原文件内容与误删项 |
| `dg url [--console] [--copy]` | 输出（并可选复制到剪贴板）MCP 接入地址或 Web 控制台地址 |
| `dg set-password [--generate] [--stdin] [--copy]` | 轮换 Owner 密码（`0600` 加盐 `scrypt`，即时生效并使旧会话失效） |
| `dg serve [--host H] [--port N]` | 在前台直接运行 ASGI 网关进程 |

## 公网隧道健康探测与自愈

独立节点启用公网隧道时，网关内置后台探测器每 30 秒通过公共 DoH 解析公网 A 记录（绕过 Tailnet Split-DNS 与本机 fake-IP），锁定公网 IP 并带 SNI/Host 访问 `https://<publicBaseUrl>/healthz`，同时校验 HTTP 200、Cloudflare `cf-ray` 响应头与 `{"ok": true}` 响应体。连续 3 次失败自动通过 launchd/systemd 重启隧道守护（5 分钟冷却、最多连续自愈 3 次），状态实时写入 `/<pathSecret>/status` 的 `tunnelHealth`、`dg status`、`dg doctor` 与控制台顶部告警横幅；`check-infra-health.sh` 也会在隧道非健康时纳入邮件告警。

## HTTP 与 WebSocket 路由契约

| 路由 | 鉴权方式 | 用途 |
| :--- | :--- | :--- |
| `/<pathSecret>/mcp` | OAuth 2.1 Bearer（按令牌设备 Scope 隔离） | 统一 Streamable HTTP MCP 接入点 |
| `/<pathSecret>/nodes/<node>/mcp` | OAuth 2.1 Bearer（单节点专属） | 单机物理隔离 Streamable HTTP MCP 接入点 |
| `/<pathSecret>/nodes/enroll` | 单次短时节点接入码（带失败限流） | `dg join` 节点首次注册换取专属长连接凭据 |
| `/<pathSecret>/nodes/ws` | 节点专属 Bearer 凭据 | 工作节点出站反向 WebSocket RPC 与状态同步长连接 |
| `/<pathSecret>/nodes/<node>/shots/<name>` | 能力 URL | 跨节点只读截图透明中继路由 |
| `/` | Owner 密码或单次配对码 Cookie | 根路径全页面自服务总控台（支持 `console.tailnetOnly=true` 锁定仅限 Tailscale 内网与本机回环可达，公网返回 `404`） |
| `/approve` 与 `/<pathSecret>/approve` | Owner 登录态免密或密码配对码 | OAuth 浏览器授权审批页（开启双平面隔离时自动跳转至 Tailscale 内网总控台域名并复用登录态免密一键批准） |
| `/<pathSecret>/audit` | Owner 密码或单次配对码 Cookie | 兼容控制台入口（提供添加机器一键命令向导、AI 连接器地址复制、已授权客户端一键吊销、在线改密与审计时间线） |
| `/<pathSecret>/shots/<name>` | 能力 URL | 本机只读扁平截图分发路由 |
| `/<pathSecret>/status` | 仅限本机回环 | 供 `dg status` 读取的本机实时状态快照（含 `tunnelHealth` 公网边缘探测与自愈状态；携带代理转发头一律拒绝） |
| `/healthz` | 公开探活 | 返回 `{ok, deviceName, version}` |
| `/register`、`/authorize`、`/token`、`/revoke`、`/.well-known/*` | OAuth 2.1 + RFC 9728 | 动态客户端注册（DCR）、PKCE、按节点资源元数据发现、Refresh 权限钳制与令牌吊销 |

## MCP 能力域概览

| 能力域 | 代表工具 | 核心特性 |
| :--- | :--- | :--- |
| 设备与终端 | `device.info`、`shell.exec` | 汇报设备工况、锁屏状态、隧道状态、安全档位与已授权节点拓扑；命令经四区策略引擎、敏感路径守卫与 `rm` 废纸篓垫片保护，超长输出自动落盘保存完整副本 |
| 节点规则与技能 | `rules.list`、`rules.read`、`skill.list` | 规则与技能归属被控节点：`rules.read` 由目标节点每次实时读取本机 `rulesFiles`（如 `AGENTS.md`，不截断、不缓存启动快照），`device.info` 汇报规则文件 hash；虚拟 `remoteNodes` 同样支持——在 Hub 配置 `remoteNodes.<name>.rulesFiles` 并由 Hub 实时读取，同时自动纳入远端 MCP `initialize` 返回的 `instructions`（`mcp:instructions` 源）；Web 控制台「授权与安全 → 节点规则」可直接编辑保存 Hub 本机与虚拟 remoteNode 的 Hub 侧规则文件，保存后下次 `rules.read` 立即生效；Hub 客户端控制哪台机器就读取哪台的规则，各节点互不串用 |
| 文件与视觉 OCR | `fs.read`、`fs.write`、`fs.edit`、`fs.undo`、`fs.list`、`fs.search` | 支持尾部偏移、行区间切片、批量读取与 `ocr=True` 原生 Apple Vision 图片识字；写入与编辑自动留存 SHA-256 快照并支持缩进自适应匹配与回滚 |
| 下游 MCP 挂载 | `mount.tools`、`mount.call`、`gui.*` | 声明式挂载任意 stdio MCP（macOS 默认集成 `lcu mcp` 并在空闲后自动重置 REPL，远端工作节点的挂载工具亦可经 Hub 透明路由调用） |
| 异步作业与技能 | `job.start`、`job.wait`、`job.status`、`job.output`、`job.cancel`、`job.list`、`skill.list`、`skill.run` | 编排 `codex`、`opencode`、`claude` 及内置 `shell`，支持 Git Worktree 隔离、会话续接、隐式 Git 快照引用与运行期自动 `caffeinate` 防休眠 |
| 可恢复工作流 | `workflow.run`、`workflow.status`、`workflow.cancel` | AST 沙箱化 Python 编排（内置 `agent`、`parallel`、`pipeline`、`phase`、`shell` 以及 Code Mode 原语 `fs_read`、`fs_list`、`fs_search`、`fs_write`、`fs_edit`、`mount_call`），支持步骤级断点缓存续跑 |

## 分层目录结构

源码遵循严格自上而下的单向依赖：`cli`、`server`、`console` → `tls`、`nodes`、`tools`、`mounts`、`orchestration` → `guard`、`auth` → `core`。运行态数据统一遵循 XDG 规范收敛于 `DG_HOME`（默认 `~/.config/device-gateway/`）。

## 安全提示

- 通过隧道对公网暴露前，请确保已设置高强度 Owner 密码（`dg set-password`）与高熵随机 `pathSecret`。
- 切勿提交或分享 `~/.config/device-gateway/` 下的任何运行态文件（`auth.json`、`gateway.db`、`config.jsonc`、`audit/`）。
- 网关内置的三层多机权限隔离、四区目录策略、出口凭据脱敏与写前快照属于纵深防御措施；将个人工作站或服务器暴露为远程 MCP 端点仍需机主自行评估操作风险。

## 许可证

[MIT License](LICENSE) — Copyright (c) 2026 ymqy

### GUI 任务生命周期

每台设备共用一个 GUI 后端。推荐调用顺序：`gui.session_begin` 获取临时任务标识
`gui_session_id`，每次 `gui.js` 携带同一标识，任务完成或取消时用相同标识调用
`gui.js_reset`。下一项任务重新获取标识并初始化。过期或其他任务的标识不得执行或重置当前会话。
原有客户端仍可在未被独占的设备上使用不带标识的调用；旧客户端之间没有聊天级隔离。
总控台可手动释放空闲会话。旧客户端默认新配置空闲 30 秒兜底；独占任务默认 300 秒，已有配置保留原值，通过
`mounts.gui.idleResetSeconds` 和 taskIdleResetSeconds 调整。空闲超时不是任务结束信号，长时间思考后需要重新获取标识和读取界面。
重置清除 JS 变量，不等价于退出应用；原生临时浏览器资源的生命周期由 LCU 管理。
