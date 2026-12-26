# DeviceGateway 架构与部署设计

## 1. 设计目标与边界

DeviceGateway 遵循「一台设备对应一个无状态 Streamable HTTP MCP 端点」的核心模型，使云端或桌面客户端通过单次 OAuth 2.1 授权即可安全调用本机终端、文件系统、异步编码 Agent、可恢复工作流与声明式挂载的下游 MCP 服务。

核心工程原则：
- **单一命令行与 Web 控制台双中心**：所有本机生命周期、守护服务、隧道托管、TCC 权限触发与日常巡检统一由 `dg` CLI 承担；所有可视化观测、目录权限热调整、快照行级 Diff 审查与工作流调度统一由 `/<pathSecret>/audit` Web 控制台承担，不维护冗余的原生桌面 GUI 客户端。
- **严格单向分层依赖**：核心能力层绝不反向感知上层路由、控制台视图或测试辅助逻辑。
- **纵深防御与可逆变更**：任何敏感凭据目录在文件系统与 Shell 两侧同步封锁；所有工具返回出口自动执行高危密钥脱敏；文件写入、编辑与 `rm` 删除默认留存快照并支持一键还原；全局提供 `normal`、`read_only`、`paused` 三档实时安全阀门。

## 2. 模块拓扑与单向依赖

```text
src/device_gateway/
├── core/                  # 基础层：配置与路径契约（config.py）、SQLite WAL 状态库（db.py）、通用纯函数（utils.py）
├── guard/                 # 防护层：四区与目录 ACL 引擎（paths.py）、Shell 策略与出口脱敏（shell.py）、快照与 Diff（snapshots.py）
├── auth.py                # 鉴权层：OAuth 2.1 DCR + PKCE、scrypt 密码校验、一次性配对码与 /approve 审批路由
├── mounts.py              # 挂载层：macOS TCC 责任剥离启动器（-m device_gateway.mounts）、stdio 会话自愈与 mount.* 工具
├── tools/                 # 原生工具层：设备探针与受控终端（system.py）、外科手术文件读写与按需编译 Vision OCR（fs.py）
├── orchestration/         # 编排层：Agent 适配器与 Worktree（adapters.py）、异步作业与防休眠（jobs.py）、AST 工作流（workflows.py）
├── console/               # 控制台层：语义投影（presenter.py）、视图渲染（renderer.py）、动作路由（routes.py）与独立静态资源（static/）
├── server.py              # 服务层：GatewayMCPServer（全局安全闸门 + 出口脱敏）、尾部逆向审计读写与无状态 Starlette ASGI 应用
└── cli/                   # 命令行层：统一 dg 命令集（main.py）、无头 TCC 归属桩编译与 launchd 双服务编排（service.py）
```

依赖方向严格固定为：
`cli` · `server` · `console` → `tools` · `mounts` · `orchestration` → `guard` · `auth` → `core`。

## 3. 状态分层与运行态布局（`DG_HOME`）

所有运行态数据遵循 XDG 规范集中于 `DG_HOME`（默认 `~/.config/device-gateway/`，兼容 `$XDG_CONFIG_HOME/device-gateway`），不污染用户主目录也不向工作仓库散落可变状态：

| 路径 | 职责 | 生命周期 |
| :--- | :--- | :--- |
| `config.jsonc` 与 `config.schema.json` | 网关端口、`pathSecret`、`publicBaseUrl`、`roots`、挂载与策略配置 | `dg init` 或 `dg up` 初始化，机主维护 |
| `auth.json` | Owner 密码加盐 `scrypt` 哈希（权限 `0600`） | `dg init` 创建，`dg set-password` 即时轮换 |
| `gateway.db` | 统一 SQLite WAL 数据库（OAuth 令牌、全局 `safety_mode`、一次性配对码、`path_rules`、快照索引、作业与工作流状态） | 网关自动建表与平滑迁移 |
| `audit/YYYY-MM-DD.jsonl` | 按天切分的工具调用与控制台变更审计日志 | 自动按保留期清扫历史文件；读取采用尾部逆向分块扫描 |
| `snapshots/` | SHA-256 去重文件写前内容仓（`blobs/`）与废纸篓回退暂存区（`trash/`） | 随写入、编辑与删除自动采集，支持 Diff 预览与还原 |
| `jobs/logs/` | 后台编码 Agent 原始日志与 `shell.exec` 超长输出完整落盘文件 | 按终态保留策略自动回收 |
| `libexec/` | `shell.exec` 前置 `rm` 废纸篓拦截垫片与按需编译的 `dg-ocr` 原生 Vision 识字二进制 | 首次调用时自动生成并按源码哈希缓存 |
| `agents/`、`workflows/`、`worktrees/` | 自定义 Agent Profile（`.md`）、持久化工作流（`.py`）与隔离 Git Worktree | 机主或编排工具维护 |
| `shots/` | `/<pathSecret>/shots/<name>` 只读截图分发目录 | 访问时自动清理超期截图 |
| `logs/` | `dg-server.{out,err}.log` 与 `dg-tunnel.{out,err}.log` | `launchd` 标准输出与错误重定向 |

## 4. 安全与权限模型

### 4.1 四区路径防护与在线目录 ACL

路径守卫（`guard/paths.py`）结合硬编码高危边界与 SQLite `path_rules` 最长前缀匹配执行判定（基于文件与 WAL 的 `stat` 指纹做进程内缓存，跨进程修改毫秒级生效且免去每次工具调用重复建连）：

1. **`Zone.SECRET`（绝对禁区，不可覆盖）**：`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.cloudflared`、`~/Library/Keychains`、浏览器与密码库目录，以及 `DG_HOME` 自身的核心状态文件。无论在 `fs.*` 还是 `shell.exec`（含参数路径读取与重定向目标）中均强制拦截。
2. **在线 `path_rules` 最长前缀规则**：支持在 Web 控制台实时将任意业务目录设为 `none`（不可见且不可读写）、`read`（只读）或 `read_write`（可读写删），无需重启网关。
3. **默认分区（`RED`、`YELLOW`、`GREEN`）**：系统目录与个人文档区默认只读且禁止 `rm`；常用开发工作区与桌面下载区允许受快照保护的写入与废纸篓删除（带单次批量删除熔断阈值）；临时目录与构建缓存目录免除批量熔断限制。

### 4.2 全局安全档位与出口密钥脱敏

- **全局安全档位（`safety_mode`）**：持久化于 `gateway.db` 的 `gateway_meta` 表，可通过 `dg mode` 或 Web 控制台顶栏即时切换：
  - `normal`：按常规工具策略放行；
  - `read_only`：在 `GatewayMCPServer.call_tool` 入口统一拒绝所有非只读工具（含写操作、终端执行、作业启动与非只读挂载调用）；
  - `paused`：紧急刹车，统一拒绝所有 MCP `tools/call` 请求。
- **双向密钥脱敏**：除审计日志落盘脱敏外，`GatewayMCPServer.call_tool` 与编码 Agent 结果提取器在返回出口统一执行 `scrub_egress_text`，自动掩码 `sk-*`、`ghp_*`、`AKIA*`、`Authorization: Bearer`、URL Basic Auth、JWT 与 PEM 私钥块，防止本地 `.env` 或报错堆栈中的凭据意外回传云端上下文。

### 4.3 macOS TCC 权限归属隔离

网关在 `dg up` 或 `dg doctor --grant` 时，于 `<DG_HOME>/libexec/DeviceGateway.app` 自动编译并签名一个极简无头 C `posix_spawn` 启动桩（Bundle ID 为 `io.local.devicegateway`，`LSBackgroundOnly=true`，不向 `~/Applications` 放置任何桌面应用图标）：
- `launchd` 直接监管 `DeviceGateway.app/Contents/MacOS/DeviceGateway <dg> serve`，既让 macOS TCC 将网关自身的自动化与文件夹权限独立归属到 `DeviceGateway.app`（与终端宿主解耦），又保证 `dg serve` 异常退出时由 `launchd` `KeepAlive` 直接拉起恢复。
- 下游 GUI 挂载（如 `lcu mcp`）通过 `python -m device_gateway.mounts` 调用 `responsibility_spawnattrs_setdisclaim` 剥离父进程 TCC 责任链，使下游二进制以自身签名身份独立管理辅助功能与录屏授权。

## 5. 编排体系与 Code Mode 工作流

针对云端对话客户端单轮工具调用次数受限与长连接易超时的问题，网关提供四级渐进执行能力：
- **同步轻量调用**：`fs.*`、`shell.exec`、`device.info` 与置顶挂载工具直接返回结构化 JSON。
- **单编码 Agent 异步作业（`job.*`）**：后台非阻塞运行 `codex`、`opencode`、`claude` 或内置 `shell`，启动写模式作业前自动在脏 Git 仓库打隐式快照引用 `refs/dg-snapshots/<job_id>`（不污染用户 `git stash`），运行期间自动维持 `caffeinate` 防止系统空闲休眠。
- **多作业扇入等待（`job.wait`）**：单次阻塞等待多个并行子作业收敛并汇总结果与会话 ID。
- **AST 沙箱可恢复工作流（`workflow.*` + Code Mode）**：在受 AST 静态白名单校验的异步 Python 脚本中，除 `agent`、`parallel`、`pipeline`、`phase`、`shell` 外，可直接调用受 `guard/paths.py` 与 `safety_mode` 保护的 `fs_read`、`fs_list`、`fs_search`、`fs_write`、`fs_edit` 与 `mount_call` 原语，在一次 MCP 调用内完成跨文件检索、过滤与聚合，并将步骤输出持久化到 SQLite 以支持断流续跑。

## 6. 公网命名隧道与多设备部署

```text
云端或桌面 MCP 客户端
   │  HTTPS + OAuth 2.1 Bearer
   ▼  https://<device>.example.com/<pathSecret>/mcp
Cloudflare Named Tunnel（出站 QUIC 长连接，本机零入站端口）
   │
   ├── launchd: io.local.dg-tunnel      (cloudflared tunnel --config ~/.cloudflared/config.yml run)
   └── launchd: io.local.devicegateway  (DeviceGateway.app -> dg serve @ 127.0.0.1:7788)
```

新设备上线步骤（安装、配置、运行严格解耦）：
1. **安装**：安装 `dg`（及按需使用的外部 CLI `cloudflared`、`rg`、`lcu`）。
2. **配置**：执行 `dg init --domain mac.example.com`，按隐藏输入提示粘贴一次 Cloudflare Tunnel Token，仅生成 `~/.config/device-gateway/{config.jsonc,auth.json}` 与 `~/.cloudflared/{dg-tunnel.token,config.yml}`（均 `0600`），不启动任何进程。
3. **运行**：执行 `dg up` 按配置自动注册并拉起网关与隧道双 `launchd` 服务，再用 `dg status --public` 验证连通性。
4. 若本地网络启用了透明代理，需确保对 `argotunnel.com`（含 `*.v2.argotunnel.com`）与目的端口 `7844`（TCP 与 UDP）放行直连。

## 7. 本地开发与验证规范

```bash
uv sync
uv run ruff check
uv run pytest -q
```

所有单元与集成测试均通过 `tests/conftest.py` 的 `autouse` 夹具隔离在临时 `DG_HOME` 中运行，绝不触碰宿主机真实的 `~/.config/device-gateway/` 与 `~/Library/LaunchAgents/`。
