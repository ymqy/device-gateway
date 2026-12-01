# 开发文档

## 技术栈

- Python 3.12（uv 管理：`uv python install 3.12`，`uv sync`）
- `mcp`（官方 `MCPServer` + `StreamableHTTP` + stdio `ClientSession`）、`pydantic>=2.10`
- `click`（CLI `dg`）、`json5`（`.jsonc` 配置）、`httpx2`、`pytest` + `ruff`
- SQLite WAL（`gateway.db`）；`trash` CLI（`libexec/rm` PATH shim）

## 分层目录结构

依赖方向严格向下：`cli/` · `server/` → `tools/` · `mounts/` · `orchestration/` → `guard/` · `auth/` → `core/`。

```text
pyproject.toml
src/device_gateway/
  __main__.py                  # `python -m device_gateway` 入口
  core/
    paths.py                   # DG_HOME 目录与路径布局
    config.py                  # Pydantic v2 Config / MountConfig (+readOnlyTools) / JSON Schema
    db.py                      # 统一 SQLite WAL（oauth_records, jobs, workflow_runs/steps）
    markdown.py                # atomic_write() + parse_frontmatter() 公共解析
  guard/
    fs_guard.py                # roots 边界 + 敏感路径黑名单 + worktrees/shots 放行
    shell_policy.py            # shlex 拒绝表 + libexec/rm PATH shim
  auth/
    provider.py                # OAuth 2.1 + scrypt Owner 密码 + RateLimiter
    web.py                     # 共享 CSRF/限流/HTML 骨架：/<secret>/approve 与 /<secret>/audit
  server/
    mcp.py                     # GatewayMCPServer(MCPServer) 动态挂载路由与结构化错误
    audit.py                   # AuditWriter + AuditMiddleware + 日审计读取
    app.py                     # ASGI 装配、lifespan、/healthz、/status、/shots、/revoke
  tools/
    device.py                  # device.info
    shell.py                   # shell.exec
    fs.py                      # fs.read (+offset) / fs.write / fs.edit / fs.list / fs.search
  mounts/
    manager.py                 # MountManager（长驻 stdio MCP、-32601 兼容、注解覆写）
  orchestration/
    adapters.py                # Codex / OpenCode / Claude 结构化适配器 + TemplateAdapter + Schema 校验
    profiles.py                # AgentProfile 扫描 + SKILL.md（skill.list / skill.run）
    worktrees.py               # Git worktree 隔离分支创建与清理
    jobs.py                    # JobManager（L1-L3：resume_job_id / mode / worktree / wait / request_id）
    workflows.py               # WorkflowManager（L4：AST 沙箱 + SQLite 断点续跑）
  cli/
    main.py                    # dg CLI: init / serve / status / doctor / install-launchd / uninstall-launchd
    launchd.py                 # macOS LaunchAgent plist 与 bootstrap/bootout
tests/
  conftest.py                  # DG_HOME 隔离夹具 + `-m live` 标记控制
  helpers.py                   # 真实子进程网关、OAuth DCR 与 MCP 会话公共辅助
  fixtures/fake_mcp_server.py
  unit/                        # 纯单测（无真实外网/OAuth 进程）
  integration/                 # 真实子进程端到端 + live 测试
docs/                          # DESIGN.md / REQUIREMENTS.md / DEPLOYMENT.md / SMOKE.md
```

## 硬性约定（CR 检查点）

1. **工具总预算 ≤ 30 个**，工具 `description` 一律英文；写操作必须带 `destructiveHint=True`。
2. 工具返回统一 `{"ok": bool, ...}` 结构化 JSON 文本。
3. 所有路径操作必须过 `fs_guard`；shell 必须过 `shell_policy`；禁止跨层反向依赖。
4. 状态只存 `DG_HOME`（默认 `~/.device-gateway/`，测试严格用环境变量隔离）。
5. 每次修改后必须通过 `uv run ruff check` 与 `uv run pytest -q`。

## 本地开发

```bash
cd ~/device-gateway
uv sync --offline
uv run dg init --dev
DG_HOME=.dev uv run dg serve --port 7788
curl -s http://127.0.0.1:7788/healthz
uv run pytest -q && uv run ruff check
uv run pytest -q -m live
```
