# DeviceGateway

将一台 Mac 暴露为单个无状态 MCP 端点（OAuth 2.1 + DCR + PKCE），统一提供受策略保护的 Shell、外科手术级文件读写与 Apple Vision OCR、本地编码 Agent 异步编排、AST 沙箱可恢复工作流、桌面操控挂载（`LCU`）以及本机或远端均可访问的 Web 控制台。

- 架构与部署文档：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 生态调研与演进路线图：[docs/ROADMAP.md](docs/ROADMAP.md)

## 快速上手（安装 · 配置 · 运行三步解耦）

```bash
# 1. 安装：只装命令行程序，不改配置、不起服务
uv tool install git+https://github.com/ymqy/device-gateway

# 2. 配置：只生成 ~/.config/device-gateway 配置与密码（加 --domain 可一并生成 0600 隧道配置）
dg init --domain my-mac.example.com

# 3. 运行：按现有配置启动常驻服务（若已配公网隧道则自动一并拉起）
dg up
```

启动后执行 `dg url --copy` 复制接入地址粘贴至 Gemini 自定义 MCP，执行 `dg open` 可在本机免密打开 Web 控制台。

### 源码克隆与本地开发调试

```bash
git clone https://github.com/ymqy/device-gateway.git
cd device-gateway && uv sync
uv run dg init --dev
DG_HOME=.dev uv run dg serve --port 7788
```

## CLI 命令一览

| 命令 | 说明 |
| :--- | :--- |
| `dg init [--domain HOST] [--dev]` | 初始化 `~/.config/device-gateway` 配置与 Owner 密码（传 `--domain` 时按提示一并生成 `0600` 隧道配置，绝不启动服务） |
| `dg up` | 按现有配置安装并启动后台常驻服务（若已配置公网隧道则自动一并拉起，可用 `--no-tunnel` 跳过） |
| `dg down` | 停止运行中的后台常驻服务（保留配置与审计库） |
| `dg restart` | 通过 `launchctl kickstart` 热重启运行中的常驻服务 |
| `dg uninstall [--remove-app]` | 卸载 `launchd` 服务定义（可选将无头 `DeviceGateway.app` 移入废纸篓） |
| `dg open [--home] [--copy-url]` | 本机签发单次短时解锁票据并直接打开 Web 控制台（或打开 `DG_HOME`、复制 MCP 地址） |
| `dg pair [--ttl 90] [--copy]` | 签发一次性短时配对码（`XXXX-XXXX`），供手机或跨设备在审批页与控制台免输长密码登录 |
| `dg mode [normal\|read_only\|paused]` | 查询或即时切换全局安全档位（正常模式、全局只读、紧急暂停） |
| `dg status [--public] [--json]` | 查看网关运行态、全局安全档位、挂载状态、后台作业与可选公网隧道连通性探测 |
| `dg doctor [--grant] [--open PANE]` | 自检运行环境；`--grant` 触发归属于 `DeviceGateway.app` 的 TCC 授权弹窗，`--open` 直达系统隐私设置面板 |
| `dg logs [-f] [--tunnel] [--all] [-n N]` | 查看或实时追踪网关与隧道日志 |
| `dg undo [SNAPSHOT_ID] [--path P] [--list] [--diff]` | 列出写前快照、预览行级 Unified Diff 或一键还原文件内容与误删项 |
| `dg url [--console] [--copy]` | 输出（并可选复制到剪贴板）MCP 接入地址或 Web 控制台地址 |
| `dg set-password [--generate] [--stdin] [--copy]` | 轮换 Owner 密码（`0600` 加盐 `scrypt`，即时生效并使旧会话失效） |
| `dg serve [--host H] [--port N]` | 在前台直接运行 ASGI 网关进程 |

## HTTP 路由契约

| 路由 | 鉴权方式 | 用途 |
| :--- | :--- | :--- |
| `/<pathSecret>/mcp` | OAuth 2.1 Bearer | 无状态 Streamable HTTP MCP 接入点 |
| `/<pathSecret>/audit` | Owner 密码或单次配对码 Cookie | Web 控制台（全局安全档位、目录权限热配置、快照行级 Diff 与一键还原、工作流与作业编排、审计时间线） |
| `/<pathSecret>/approve` | Owner 密码或单次配对码 | OAuth 浏览器授权审批页（带同源校验与按 IP 失败限流） |
| `/<pathSecret>/shots/<name>` | 能力 URL | 只读扁平截图分发路由（按保留期自动清扫过期图片） |
| `/<pathSecret>/status` | 仅限本机回环 | 供 `dg status` 读取的本机实时状态快照（携带任何代理转发头一律拒绝） |
| `/healthz` | 公开探活 | 返回 `{ok, deviceName, version}` |
| `/register`、`/authorize`、`/token`、`/revoke`、`/.well-known/*` | OAuth 2.1 | 动态客户端注册（DCR）、PKCE、Refresh 轮换与令牌吊销 |

## MCP 能力域概览

| 能力域 | 代表工具 | 核心特性 |
| :--- | :--- | :--- |
| 设备与终端 | `device.info`、`shell.exec` | 汇报设备工况、锁屏状态、隧道状态与安全档位；命令经四区策略引擎、敏感路径守卫与 `rm` 废纸篓垫片保护，超长输出自动落盘保存完整副本 |
| 文件与视觉 OCR | `fs.read`、`fs.write`、`fs.edit`、`fs.undo`、`fs.list`、`fs.search` | 支持尾部偏移、行区间切片、批量读取与 `ocr=True` 原生 Apple Vision 图片识字；写入与编辑自动留存 SHA-256 快照并支持缩进自适应匹配与回滚 |
| 下游 MCP 挂载 | `mount.tools`、`mount.call`、`gui.*` | 声明式挂载任意 stdio MCP（默认集成 `lcu mcp` 并在空闲后自动重置 REPL，子进程通过 `responsibility_spawnattrs_setdisclaim` 独立承担 TCC 归属） |
| 异步作业与技能 | `job.start`、`job.wait`、`job.status`、`job.output`、`job.cancel`、`job.list`、`skill.list`、`skill.run` | 编排 `codex`、`opencode`、`claude` 及内置 `shell`，支持 Git Worktree 隔离、会话续接、隐式 Git 快照引用与运行期自动 `caffeinate` 防休眠 |
| 可恢复工作流 | `workflow.run`、`workflow.status`、`workflow.cancel` | AST 沙箱化 Python 编排（内置 `agent`、`parallel`、`pipeline`、`phase`、`shell` 以及 Code Mode 原语 `fs_read`、`fs_list`、`fs_search`、`fs_write`、`fs_edit`、`mount_call`），支持步骤级断点缓存续跑 |

## 分层目录结构

源码遵循严格自上而下的单向依赖：`cli`、`server`、`console` → `tools`、`mounts`、`orchestration` → `guard`、`auth` → `core`。运行态数据统一遵循 XDG 规范收敛于 `DG_HOME`（默认 `~/.config/device-gateway/`）。

## 安全提示

- 通过隧道对公网暴露前，请确保已设置高强度 Owner 密码（`dg set-password`）与高熵随机 `pathSecret`。
- 切勿提交或分享 `~/.config/device-gateway/` 下的任何运行态文件（`auth.json`、`gateway.db`、`config.jsonc`、`audit/`）。
- 网关内置的四区目录策略、出口凭据脱敏与写前快照属于纵深防御措施；将个人工作站暴露为远程 MCP 端点仍需机主自行评估操作风险。

## 许可证

[MIT License](LICENSE) — Copyright (c) 2026 ymqy
