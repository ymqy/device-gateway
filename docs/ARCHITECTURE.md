# DeviceGateway 架构与部署设计

## 1. 设计目标与边界

DeviceGateway 支持「单机直连」与「统一单域名 Hub + 多机反向接入（`dg join`）」两种同构拓扑：全网只需在常驻节点维护唯一公网子域名与一条 Cloudflare 隧道，其余个人工作站与云主机均通过纯出站加密 WebSocket 长连接反向汇入，并在入口令牌、节点本地主权与 Hub 限时租约三道边界上实施最小权限硬隔离。

核心工程原则：
- **单一命令行与 Web 控制台双中心**：所有本机生命周期、跨平台守护服务（macOS `launchd` 与 Linux `systemd --user`）、隧道托管、节点接入与 TCC 权限诊断统一由 `dg` CLI 承担；所有可视化观测、多机档位与限时租约控制、目录权限热调整、快照行级 Diff 审查与工作流调度统一由 `/<pathSecret>/audit` Web 控制台承担，不维护冗余的原生桌面 GUI 客户端。
- **安装、配置、运行三步解耦**：软件包分发可由 `mise` 或 `uv tool` 独立托管；`dg init` 与 `dg join` 仅写入 `0600` 配置文件；`dg up` 与 `dg down` 仅管理后台守护生命周期。
- **严格单向分层依赖**：核心能力层绝不反向感知上层路由、控制台视图或测试辅助逻辑。
- **纵深防御与可逆变更**：任何敏感凭据目录在文件系统与 Shell 两侧同步封锁；所有工具返回出口自动执行高危密钥脱敏；文件写入、编辑与 `rm` 删除默认留存快照并支持一键还原；全局与单节点均支持实时只读、暂停或限时解锁阀门。

## 2. 模块拓扑与单向依赖

```text
src/device_gateway/
├── core/                  # 基础层：配置与 HubLink 契约（config.py）、SQLite WAL 状态与节点租约库（db.py）、纯函数（utils.py）
├── guard/                 # 防护层：四区与目录 ACL 引擎（paths.py）、Shell 策略与出口脱敏（shell.py）、快照与 Diff（snapshots.py）
├── auth.py                # 鉴权层：OAuth 2.1 DCR + PKCE、公私平面网络门控、按节点默认全禁 Scope 矩阵与 /approve 审批路由
├── tls.py                 # 证书层：内置 ACME v2 Cloudflare DNS-01 自动签发、后台静默续期与免重启热重载 SSLContext
├── nodes.py               # 多机网格层：Hub WebSocket 注册中心（NodeRegistry）、单次接入码兑换与节点出站长连接（NodeWorker）
├── mounts.py              # 挂载层：macOS TCC 责任剥离启动器（-m device_gateway.mounts）、stdio 会话自愈与 mount.* 工具
├── tools/                 # 原生工具层：跨平台设备探针与受控终端（system.py）、外科手术文件读写与按需编译 Vision OCR（fs.py）
├── orchestration/         # 编排层：Agent 适配器与 Worktree（adapters.py）、异步作业与防休眠（jobs.py）、AST 工作流（workflows.py）
├── console/               # 控制台层：语义投影（presenter.py）、视图渲染（renderer.py）、动作路由（routes.py）与独立静态资源（static/）
├── server.py              # 服务层：GatewayMCPServer（三层多机权限路由 + 出口脱敏）、单机隔离路由与无状态 Starlette ASGI 应用
└── cli/                   # 命令行层：统一 dg 命令集（main.py）、macOS launchd + 无头 TCC 桩与 Linux systemd --user 编排（service.py）
```

依赖方向严格固定为：
`cli` · `server` · `console` → `tls` · `nodes` · `tools` · `mounts` · `orchestration` → `guard` · `auth` → `core`。

## 3. 状态分层与运行态布局（`DG_HOME`）

所有运行态数据遵循 XDG 规范集中于 `DG_HOME`（默认 `~/.config/device-gateway/`，兼容 `$XDG_CONFIG_HOME/device-gateway`），不污染用户主目录也不向工作仓库散落可变状态：

| 路径 | 职责 | 生命周期 |
| :--- | :--- | :--- |
| `config.jsonc` 与 `config.schema.json` | 端口、`pathSecret`、`publicBaseUrl`、`roots`、挂载、策略及可选 `hub` 反向接入配置（`0600`） | `dg init` 或 `dg join` 写入 |
| `auth.json` | Owner 密码加盐 `scrypt` 哈希（权限 `0600`） | `dg init` 创建，`dg set-password` 即时轮换 |
| `gateway.db` | 统一 SQLite WAL 数据库（OAuth 令牌、全局 `safety_mode`、`hub_nodes` 节点表与限时租约、`path_rules`、快照索引、作业与工作流状态） | 网关自动建表与平滑迁移 |
| `audit/YYYY-MM-DD.jsonl` | 按天切分的工具调用与控制台变更审计日志（多机路由调用在 Hub 与执行节点本地同步双写留痕） | 自动按保留期清扫历史文件；读取采用尾部逆向分块扫描 |
| `snapshots/` | SHA-256 去重文件写前内容仓（`blobs/`）与跨平台废纸篓回退暂存区（`trash/`） | 随写入、编辑与删除自动采集，支持 Diff 预览与还原 |
| `jobs/logs/` | 后台编码 Agent 原始日志与 `shell.exec` 超长输出完整落盘文件 | 按终态保留策略自动回收 |
| `libexec/` | `shell.exec` 前置 `rm` 废纸篓拦截垫片、macOS 无头 `DeviceGateway.app` 归属桩与按需编译的 `dg-ocr` 二进制 | 按需生成并按源码哈希缓存 |
| `agents/`、`workflows/`、`worktrees/` | 自定义 Agent Profile（`.md`）、持久化工作流（`.py`）与隔离 Git Worktree | 机主或编排工具维护 |
| `shots/` | `/<pathSecret>/shots/<name>`（及跨节点 `/<pathSecret>/nodes/<node>/shots/<name>`）只读截图目录 | 访问时自动清理超期截图 |
| `logs/` | `dg-server.{out,err}.log` 与 `dg-tunnel.{out,err}.log` | `launchd` 或 `systemd --user` 标准输出与错误重定向 |

## 4. 安全与三层多机权限模型

### 4.1 统一域名多机三道硬隔离（杜绝默认全局控制）

在统一域名多机拓扑下，任意一次工具调用必须同时通过三层独立校验（取最严格交集）：

1. **第一层：端点与 OAuth 令牌级隔离（Layer 1 — Endpoint & Per-Token Scope）**
   - **单机物理隔离端点**：`/<pathSecret>/nodes/<node>/mcp` 附带独立的 RFC 9728 受保护资源元数据路由，签发的令牌与会话上下文物理锁定于 `<node>`，其余节点对该连接完全不可见。
   - **总入口默认全禁审批矩阵**：客户端访问根端点 `/<pathSecret>/mcp` 触发 `/<pathSecret>/approve` 时，所有设备默认均为「禁止访问」，机主必须显式为目标令牌勾选允许访问的设备与档位（`dg_node:<name>:<normal|read_only>`），Refresh Token 刷新时强制执行范围钳制，严防提权或抹除约束。
2. **第二层：工作节点本地主权（Layer 2 — Node-Local Sovereignty）**
   - 工作节点在 `dg join --max-mode read_only` 中设定的本地天花板、本机随时执行的 `dg mode read_only` 或 `dg mode paused`、以及本机独立的 `guard/paths.py` 与 `guard/shell.py` 规则全部在工作节点本地进程内强制执行；即使 Hub 与 OAuth 令牌放行读写，工作节点本地仍有权单方拒绝。
3. **第三层：Hub 节点档位与限时解锁租约（Layer 3 — Hub Mode & Time-Bounded Lease）**
   - 高敏节点在 Hub 侧可常态保持 `locked` 或 `read_only`，仅在需要维护时通过 `dg node unlock <node> --ttl 15m` 或 Web 控制台一键开启短时读写租约，到期自动回退常态档位。

### 4.2 四区路径防护、全局阀门与出口密钥脱敏

- **四区路径与在线 `path_rules`**：`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.cloudflared`、系统钥匙串与 `DG_HOME` 核心状态属于永久 `Zone.SECRET`，在 `fs.*` 与 `shell.exec`（含路径参数与重定向）中双重封锁；其余目录支持在控制台按最长前缀实时设为 `none`、`read` 或 `read_write`。
- **双向密钥脱敏**：`GatewayMCPServer` 与编码 Agent 结果提取器在出口统一执行 JSON 感知的 `scrub_egress_text`，自动掩码常见 API Key、`Bearer` 令牌、URL 凭据、JWT 与 PEM 私钥块，且绝不破坏结构化 JSON 报文。
- **macOS TCC 权限归属隔离**：macOS 端在 `<DG_HOME>/libexec/DeviceGateway.app` 自动维护无头 `LSBackgroundOnly` 启动桩供 `launchd` 监管，下游 GUI 挂载（如 `lcu mcp`）通过 `-m device_gateway.mounts` 剥离父进程责任链独立承载录屏与辅助功能授权。

## 5. 单域名内外网分流与公私双平面硬隔离拓扑

支持在同一域名（如 `https://dg.example.com`）下实现**公网纯 API 数据平面**与**Tailscale 内网受鉴权控制平面**的物理端口级双平面硬隔离：
- **公网数据平面（公网 DNS 解析至 Cloudflare Tunnel，转发到本地明文 HTTP 端口 `127.0.0.1:7788`）**：仅暴露 MCP 协议路径、OAuth 令牌端点、截图与工作节点反向 WebSocket；公网访问根路径 `/`、控制台或 `/approve` 在隧道边缘白名单、`Cf-*` 请求头校验与本地物理监听端口隔离（`7788` 口拒绝一切非本机回环的控制面请求）三重机制下统一返回 `404`。
- **Tailscale 内网控制平面（内网 Split-DNS 将同一域名定向至 Hub 的 Tailscale IP，经 `tailscale serve --tcp=443` 转发至本地 `dg serve` 热重载 TLS 端口 `127.0.0.1:7789`）**：根路径 `/` 提供全页面自服务总控台，**内网访问同样强制要求 Owner 密码（`scrypt`）或短时单次配对码登录鉴权**；鉴权通过后可一站式生成新机器接入码与一键安装命令、复制各节点 MCP 地址、吊销已授权客户端与轮换 Owner 密码，并在同一登录会话内完成 `/approve` 客户端精细化设备授权。

```text
云端或桌面 MCP 客户端（Gemini / Claude / IDE）
   │  HTTPS + OAuth 2.1 Bearer（按令牌绑定单机或多机 Scope）
   ▼  https://dg.example.com/<pathSecret>/nodes/<node>/mcp  或  /<pathSecret>/mcp
Cloudflare Named Tunnel（全网唯一子域名，仅常驻 Hub 节点运行一条隧道）
   │
   ▼  常驻 Hub 节点（如 24h Mac mini 或云主机，127.0.0.1:7788）
   ├── 本机工具与编排栈（直接执行于 Hub 宿主机）
   ├── 出站 WebSocket 反向隧道 ◀── 工作节点 A（如随身 MacBook Pro：免隧道，带本地 LCU GUI 挂载）
   └── 出站 WebSocket 反向隧道 ◀── 工作节点 B（如 Linux 服务器：systemd --user 守护，免隧道）
```

## 6. 本地开发与验证规范

```bash
uv sync
uv run ruff check
uv run pytest -q
```

所有单元与集成测试均通过 `tests/conftest.py` 的 `autouse` 夹具隔离在临时 `DG_HOME` 中运行，绝不触碰宿主机真实的 `~/.config/device-gateway/`、系统 `launchd` 或 `systemd` 目录。
