# DeviceGateway 设计文档

> 状态：v1.1 定稿（2026-12-01）。本文是实现的唯一依据，改动需先改本文。

## 1. 目标

让 Gemini（网页版与 macOS 桌面客户端的 Connectors → Custom → Cloud MCP）通过一个
HTTPS MCP 端点控制一台 Mac：shell、文件、GUI（LCU / `lcu mcp`）、本机编码 agent
（codex / opencode / claude + Markdown Profile 与 L4 确定性工作流）、Skill、以及声
明式挂载的任意本地 MCP server。

**产品语义：一台设备 = 一个自定义应用 = 一个 MCP 端点。** 应用即设备，能力全部
从同一端点的 `tools/list` 暴露。

## 2. 非目标

- 不做多用户/多租户（单 owner）
- 不做重型前后端管理面板（保留 `/<secret>/approve` 与只读 `/<secret>/audit` 页面，管理靠配置 + CLI）
- 不内置 LLM agent 循环（L1–L4 为确定性编排调度；推理与代码执行全部委托给本机 CLI）
- 不依赖 DevSpace / OpenClaw 等 harness 本体（仅吸收其交互与确定性编排原语）

## 3. 总体架构

```
                 Gemini Web / Gemini Desktop (Cloud MCP)
                        │ HTTPS + OAuth 2.1 Bearer
               ┌────────┴─────────┐
               │  Edge（可替换）    │  cloudflared → https://<host>/<secret>/mcp
               └────────┬─────────┘   （Tailscale Funnel / frp / nginx 均可替换）
   ═════════════════ 本机（每台 Mac 相同）═════════════════
               ┌────────┴──────────────────────────────────┐
               │ DeviceGateway（单进程，MCPServer + Starlette）│
               │                                           │
               │ core/          paths · config · gateway.db · markdown │
               │ guard/         fs_guard · shell_policy(shlex+rm shim) │
               │ auth/          OAuth 2.1 · scrypt · /approve & /audit  │
               │ server/        GatewayMCPServer · AuditMiddleware · ASGI │
               │ tools/         device · shell · fs(+edit/offset)       │
               │ mounts/        长驻 stdio MCP 客户端（白名单+注解覆写） │
               │ orchestration/ adapters · profiles/skills · worktrees │
               │                jobs(L1-L3) · workflows(L4 AST沙箱)    │
               │ cli/           dg CLI & launchd                       │
               └───────────────────────────────────────────┘
```

核心决策：**DeviceGateway 对 Gemini 是 MCP Server，对本机一切能力是 MCP Client /
确定性进程编排者。**

### 3.1 持久性与状态四层分布（架构不变量）

网关刻意将能力按状态生命周期拆分为四层，**禁止将有状态挂载或异步编排坍缩回单一 `shell.exec`**：

| 层 / 通道 | 持久形态 | 不可退化为无状态 CLI / `shell.exec` 的原因 |
| :--- | :--- | :--- |
| **网关 ⇄ Gemini（`/<secret>/mcp`）** | **无状态 HTTP 传输**：Streamable HTTP（`stateless_http=True`） | 不签发/不校验内存态 `Mcp-Session-Id`；Bearer 按请求查 `gateway.db`，长驻对话闲置、多节点切换与网关重启均不会触发 `404` 断连 |
| **网关 ⇄ `mounts.*`** | **进程内存持久**：长驻 stdio 共享单会话 | 保护挂载 server 内存态与隐式会话（如 `lcu mcp` 的 `cua_repl` JS 运行时），支持空闲自动重置（`idleResetSeconds` + `resetTool`），并保留独立 Schema 与注解 |
| **网关 ⇄ `job.*` / `workflow.*`** | **存储状态机持久**：`gateway.db` + 独立进程组 + 检查点 | 绕开云端工具调用超时、支持网关重启恢复与断流续跑（`resume`）、集中控制 `maxConcurrent`、提供只读轮询与结构化审计 |
| **网关 ⇄ `shell.exec` / `fs.*`** | **无状态即时调用**：单次请求闭环 | 同步过 `guard/`（`shell_policy` 拒绝表/`rm→trash` 与 `fs_guard` 路径黑名单） |

## 4. 工具面（精简置顶 21 个原生 + 2 个置顶 LCU `gui.*` = 23，全量通过 `mount.call` 穿透）

| 工具 | 说明 | 关键注解 |
| :--- | :--- | :--- |
| `device.info` | 设备名/系统/uptime/磁盘/挂载状态/已装全局 Skills | 只读 |
| `shell.exec` | 同步执行（默认 60s 超时，`rm` 经红/黄/绿分区与批量熔断后进 `~/.Trash`，拦截物理硬删） | `destructiveHint=true` |
| `fs.read` | 读取文件（`roots` 为空时全盘只读；支持负 `offset` 从 EOF 倒读、`start_line`/`end_line` 行号切片与 `paths` 批量只读；密钥目录始终禁止） | 只读 |
| `fs.write` / `fs.edit` | 写/追加文件并自动拍摄 SHA-256 写前快照；`fs.edit` 精确唯一替换优先，未命中时回退行尾空白剥离与相对缩进自适应对齐唯一匹配 | `destructiveHint=true` |
| `fs.undo` | 按 `snapshot_id` 或 `path` 一键还原写改或从废纸篓恢复（新建文件移入 `~/.Trash`） | 非破坏性 |
| `fs.list` / `fs.search` | 目录列表（支持 `depth` 递归树并自动跳过 `.git`/构建缓存/密钥目录） / `rg`（或 `grep`）内容搜索 | 只读 |
| `mount.tools` / `mount.call` | 查询与穿透调用所有已挂载 MCP 的全量工具（支持非置顶或自定义挂载的动态工具） | `tools` 只读，`call` 破坏性 |
| `job.start` | 启动异步 CLI/Profile 作业（`agent="shell"` 内置策略门控 shell；支持 `mode`、`model`、`effort`、`worktree`、`resume_job_id`、`request_id`、`output_schema`；写作业前自动打 Git `refs/dg-snapshots/<job_id>`） | `destructiveHint=true` |
| `job.wait` | 批量阻塞等待 1–16 个 `job_ids` 合流返回干净 `result`/`session_id`/`branch`（≤ 45s） | 只读 |
| `job.status` / `job.output` | 增量轮询进度 + 结构化结果；`job.status` 含脱敏 `progress` + `error_kind`/`hint`；按 cursor 拉全量 `.log` | 只读 |
| `job.cancel` / `job.list` | 终止进程组；列出最近作业 | `cancel` 为 write，`list` 只读 |
| `skill.list` / `skill.run` | 列出 `skills` 与 `profiles`，或传 `name` 只读读取完整 `SKILL.md`；注入 `SKILL.md` 启动作业 | `list` 只读，`run` 为 write |
| `workflow.run` | 在 AST 沙箱运行多 Agent 工作流（`script`/`name`、`mode`、`resume_id`、`wait_seconds`） | `destructiveHint=true` |
| `workflow.status` | 查询工作流步骤与事件（可 `wait_seconds`），不传 `workflow_id` 时列最近 runs | 只读 |
| `workflow.cancel` | 取消运行中工作流及关联子作业 | `destructiveHint=true` |
| `gui.*` | 挂载 LCU（`lcu mcp`）：`gui.js`（`cua_repl` JS 运行时）+ `gui.js_reset`（空闲 5 分钟自动重置；应用级授权由 `lcu apps allow` / Touch ID 控制） | 按源注解（免逐步确认弹窗） |

挂载工具命名：`<mount_prefix>.<original_tool>`，如 `gui.js`、`gui.js_reset`。

## 5. 关键流程

### 5.1 OAuth（Gemini 主路径：DCR）

1. Gemini 添加 `https://<host>/<secret>/mcp` → 网关 401 + `WWW-Authenticate` → DCR
   注册 → 弹浏览器授权页 `/<secret>/approve`。
2. 授权页要求输入 Owner 密码（`auth.json` 加盐 `scrypt` 哈希，Mode `0600`，含按
   IP 限流与同源 CSRF 校验）。
3. 实现 access + refresh + `/revoke`；过期凭据与孤儿 DCR client 在 `gateway.db`
   的 `oauth_records` 单表内自动清理。

### 5.2 L1–L4 编排体系（绕开网页超时 + 断流续跑）

- **L1 结构化适配器与多轮续聊**：默认 `codex` / `opencode` / `claude` 自动启用结构
  化 CLI 参数（JSON 事件流 + 最终答复文件），提取 `session_id` 与干净 `result`；
  `agent="shell"` 为内置策略门控异步 shell（`shell_policy` 拒绝 + `rm→trash` shim，
  不可 `read_only`）。`effort` 按模型原生值透传（任意安全 token，不硬编码档位枚举）：codex
  `model_reasoning_effort`、claude `--effort`、opencode `model#variant`（需同时提供
  `model`）+ `DG_EFFORT`、自定义模板 `DG_EFFORT`；Profile frontmatter 支持 `effort`、
  `args`（禁用沙箱/输出协议覆盖参数，并写入 `DG_EXTRA_ARGS` / `{args}`）及
  `resume_job_id` 继承。
  传入 `resume_job_id` 原地续聊（禁止 `read_only` 提权为 `workspace_write`）。若在
  `config.jsonc` 自定义了 `agents.<name>` 模板，则回退 `TemplateAdapter`。
  作业进度 `job.status` 含脱敏 `progress`（≤80 字符里程碑，尾部 `max_items`，
  折叠连续重复）；失败 `error_kind`（`auth_required|quota_exceeded|invalid_request|
  runtime_error|lost|policy_denied`，并在模型/CLI 拒绝档位时提取可用值写入 `hint`）；
  `job.status`/`job.wait`/`job.list` 返回。
- **L2 角色 Profile 与读写边界**：扫描 `<cwd>/.agents/*.md` 与 `<DG_HOME>/agents/*.md`，
  复用 Markdown Frontmatter 解析器注入 `agent`、`model`、`mode` 与角色指令。
- **L3 合流等待与 Worktree 隔离**：`job.wait(job_ids, timeout)` 通过条件变量零轮
  询唤醒等待多路并发合流；`worktree=true` 在 `<DG_HOME>/worktrees/<job_id>` 建
  立独立分支 `dg/<job_id>`（读写放行受管 worktree，不污染主工作区）。
- **L4 AST 沙箱工作流（断点续跑）**：`workflow.*` 将受限 Python 脚本封装入无
  `import`/无私有属性访问的异步沙箱，注入 `agent` / `parallel` / `pipeline` /
  `phase` / `shell` / `log` / `args`。每步结果按确定性 `step_key` 持久化于
  `workflow_steps`，失败或中断后可通过 `resume_id` 跳过已完成节点续跑；`agent()`
  传 `schema` 时支持校验并在失败时自动触发 1 次 `read_only` 续聊自修。

### 5.3 挂载转发（`MountConfig`）

- 挂载的 stdio server **启动时长驻、全设备共享一个会话**。
- 支持配置 `readOnlyTools` / `destructiveTools` 对第三方未正确标注的 MCP 工具做
  `ToolAnnotations` 覆写，同时处理不实现 `ping` 的 `-32601` 兼容。

### 5.4 暗路径、`shots` 与 `/audit` 人审页

- `pathSecret` 暗路径前缀覆盖 `/<secret>/mcp`、`/<secret>/shots/<name>`（7 天保
  留扁平只读截图链接）、`/<secret>/approve` 与 `/<secret>/audit`。
- **`GET/POST /<secret>/audit`**：复用 Owner `scrypt` 认证、CSRF 与按 IP 限流，
  签发 HMAC `HttpOnly; SameSite=Strict` 会话 Cookie，服务端一屏渲染挂载状态、
  最近 Workflows、Jobs 输出、当日审计时间线（标红拒绝项）以及**目录权限在线管理
  与路径试测**（`gateway.db` 的 `path_rules` 表，最长前缀匹配，热生效并覆盖 `fs.*` /
  `rm` / `job.*` / `workflow.*` 边界）。

## 6. 安全分层（红/黄/绿分区 + 可逆时光机）

| 层 | 机制 |
| :--- | :--- |
| 1 | 平台：Gemini 对 `destructiveHint=true` 操作弹确认；Handshake 自动注入 `~/.agents/AGENTS.md` 与全局 Skill 目录 |
| 2 | `guard/shell_policy.py`：`shlex` 拒绝表（含 `unlink`/`find -delete`/`git reset --hard` 等物理硬删）+ `<DG_HOME>/libexec/rm` 红/黄/绿分区校验与单次 20 文件批量熔断，合规删除转 `~/.Trash` 并记录恢复点 |
| 3 | `guard/fs_guard.py` + `guard/snapshots.py`：`roots` 为空时全盘只读（含已注册软链 Skill 目录），写改限绿/黄工作区且每次写前自动存 SHA-256 快照（30 天保留，支持 `fs.undo` / `dg undo` / `/audit` 一键还原）；写作业前自动留 `refs/dg-snapshots/<job_id>` |
| 4 | `server/audit.py`：JSONL 全量审计（30 天轮转，密钥自动脱敏）+ `/<secret>/audit` Web 人审与一键还原页 |
| 5 | Owner `scrypt` 密码鉴权（per-IP 限流 + CSRF）+ token 撤销 + 暗路径 |

## 7. 部署形态

双 launchd 服务：`io.local.devicegateway`（`uv run dg serve`）+
`io.local.dg-tunnel`（cloudflared 命名隧道）。数据目录 `<DG_HOME>` 包含
`config.jsonc`、`config.schema.json`、`auth.json`、`gateway.db`、`audit/`、
`jobs/logs/`、`shots/`、`libexec/`、`agents/`、`workflows/`、`worktrees/`。
详情见 `docs/DEPLOYMENT.md`。
