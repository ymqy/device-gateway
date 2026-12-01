# 功能需求拆分

> 依据 DESIGN.md。里程碑串行交付，每个里程碑独立可验收；一个子 agent 只做一个里程碑。
> 验收方式 = 该里程碑的自动化测试 + docs/SMOKE.md 对应用例。

## M0 — 骨架与核心服务（可连接、可认证）

| ID | 需求 | 验收标准 |
|---|---|---|
| M0-1 | 项目骨架：uv + Python 3.12，`pyproject.toml`，包名 `device_gateway`，`dg` CLI 入口 | `uv run dg --help` 可用；`uv run pytest` 通过 |
| M0-2 | 配置加载：`~/.device-gateway/config.jsonc`（支持 `DG_CONFIG` 覆盖），字段：`port`、`publicBaseUrl`、`pathSecret`、`deviceName`、`roots[]`、`agents{}`、`skillsDirs[]`、`mounts{}`、`policy{}`、`logging{}`；缺失时用默认值 + 明确报错 | 单测覆盖解析/默认值/非法值 |
| M0-3 | `dg init`：生成 config、auth.json（随机 Owner 密码 0600）、数据目录 | 幂等；重复执行不覆盖已有文件 |
| M0-4 | MCP server：FastMCP Streamable HTTP，监听 `127.0.0.1:7788`，路径 `/<pathSecret>/mcp`；`GET /healthz` 返回 `{ok, deviceName, version}`（不带 secret） | inspector/MCP client 能 initialize + tools/list |
| M0-5 | OAuth 2.1：DCR、authorize（要求 Owner 密码）、token、refresh、**revoke**；未认证请求返回 401 + `WWW-Authenticate` 资源元数据；元数据 URL 基于 `publicBaseUrl` | 脚本模拟完整 OAuth 流程拿 token 调 tools/list |
| M0-6 | Owner 审批页：本地 HTML 表单（密码校验，失败限流 5 次/分钟） | 错误密码不发 code |
| M0-7 | audit 中间件：每次 tools/call 记 JSONL（时间/工具/参数摘要/退出码/耗时；shell 命令默认不记全文） | 单测断言日志行 |
| M0-8 | `device.info` 工具：设备名、macOS 版本、uptime、磁盘、已挂载 server 列表 | 返回 JSON 合法 |

## M1 — shell 与文件（含策略引擎）

| ID | 需求 | 验收标准 |
|---|---|---|
| M1-1 | `shell.exec(cmd, cwd?, timeout?=60)`：同步执行，返回 `{stdout, stderr, exit_code, truncated}`；`destructiveHint=true` | 超时/大输出截断有标记 |
| M1-2 | policy 引擎：拒绝表（`sudo`、`dd`、`mkfs`、`diskutil`、`git clean -fdx`、`chmod -R /` 等，正则匹配管道各段）命中 → 拒绝并返回原因，不执行 | 表驱动单测 |
| M1-3 | `rm` → `trash` 重写：命令中的 `rm`（含 `rm -rf`）重写为 `trash`；`trash` 不存在时拒绝 rm 并提示安装 | 集成测试用临时目录验证 |
| M1-4 | `fs.read/fs.write/fs.list/fs.search`：限定 `roots[]`（realpath 防逃逸），write 自动建父目录，search 用 ripgrep（无则 find 回退） | 越界路径拒绝测试 |
| M1-5 | 全部工具接入 audit + 401 保护 | — |

## M2 — 异步作业与 Skill

| ID | 需求 | 验收标准 |
|---|---|---|
| M2-1 | `job.start(agent, prompt, cwd?, skill?)`：从 `agents{}` 解析 CLI 模板（内置 opencode/claude/codex 默认模板），detached spawn（`setsid`+`nohup` 语义），输出落 `jobs/logs/<id>.log`，SQLite 记状态；立即返回 `{job_id, log_path}` | 网关进程重启后 job 仍可查 |
| M2-2 | `job.status(job_id, cursor?)`：`{state: queued|running|done|failed|cancelled, exit_code?, new_output, next_check_seconds}`；增量按 cursor；单次 ≤8KB | 状态机单测 |
| M2-3 | `job.output(job_id, cursor?)` 全量增量拉取；`job.cancel(job_id)` 杀进程组 | cancel 后状态正确 |
| M2-4 | 并发上限（默认 2）：超限 queued 并说明；`job.list()` 工具 | — |
| M2-5 | `skill.list()`：扫 `skillsDirs[]`（如 `~/.agents/skills`），解析 SKILL.md frontmatter 的 name/description | 真实目录冒烟 |
| M2-6 | `skill.run(name, args?, cwd?)` = job.start + 注入 SKILL.md 全文为 prompt 前缀 | — |

## M3 — 挂载机制（cua-driver 接入）

| ID | 需求 | 验收标准 |
|---|---|---|
| M3-1 | mount manager：按 `mounts{}` 配置 spawn stdio MCP client，**启动时长驻、共享单会话**；崩溃自动重启（指数退避，上限 60s） | kill 子进程后自动恢复 |
| M3-2 | 工具展开：`<prefix>.<tool>` 合并进网关工具面；`tools[]` 白名单过滤（空=全部）；注解透传 | 白名单外工具不可见 |
| M3-3 | 内置默认挂载 `gui` = cua-driver，默认白名单 ~12 个核心工具（list_windows/get_window_state/click/type/keys/scroll/screenshot/launch_app/run_steps/open_url/set_value/press_key，以实际 tools/list 为准） | 网关启动后 tools/list 含 gui.* |
| M3-4 | 挂载 server 离线/重启中：其工具返回结构化错误而非 500 | — |
| M3-5 | `device.info` 反映挂载状态（connected/restarting/failed） | — |

## M4 — 部署与端到端

| ID | 需求 | 验收标准 |
|---|---|---|
| M4-1 | launchd 模板：`dg install-launchd` 生成两个 plist（server / tunnel），日志重定向 | 重启机器后自恢复 |
| M4-2 | 隧道脚本：`dg tunnel`（cloudflared quick tunnel 起步，支持 `--url` 固定 ingress） | 公网 https 可达 /healthz |
| M4-3 | README 快速上手 + Gemini 连接步骤（含 Desktop Cloud MCP 与 Web 两种） | 按文档从零走通 |
| M4-4 | 端到端冒烟：SMOKE.md 全用例通过（含 Gemini Desktop Cloud MCP 实测） | 见 SMOKE.md |

## 里程碑外（明确不做/推迟）

- Web 管理面板、多设备聚合单端点、Cloudflare Access 叠加、OAuth 审计 UI、
  文件上传下载、通知推送 → 推迟到 v1.x。
