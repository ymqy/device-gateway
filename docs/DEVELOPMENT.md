# 开发文档

## 技术栈

- Python 3.12（uv 管理：`uv python install 3.12`，`uv sync`）
- `mcp`（FastMCP）：Streamable HTTP server + stdio MCP client
- `click`（CLI `dg`）、`json5` 或 `json5lib`（.jsonc 配置）、`pytest` + `ruff`
- SQLite 标准库；`trash`（brew install trash，rm 重写依赖）

## 仓库结构

```
pyproject.toml
src/device_gateway/
  __main__.py          # dg CLI: init / serve / tunnel / install-launchd / client create
  config.py            # jsonc 加载 + dataclass 模型 + 校验
  app.py               # FastMCP 组装：providers 注册、中间件、路径挂载
  auth/                # OAuth 2.1: DCR / authorize 页 / token / revoke
  audit.py             # JSONL 审计中间件
  providers/
    device.py          # device.info
    shell.py           # shell.exec + policy 引擎
    fs.py              # fs.read/write/list/search
    jobs.py            # job.* + SQLite store + detached spawn
    skills.py          # skill.list/run
    mounts.py          # 挂载 manager（stdio client 长驻）+ 工具展开
  policy.py            # 拒绝表 + rm→trash 重写（纯函数，便于表驱动测试）
  paths.py             # ~/.device-gateway 数据路径
tests/                 # 单测 + 集成测试（tmp_path 隔离，禁止碰真实 HOME）
docs/                  # 本文档四件套
```

## 硬性约定（CR 检查点）

1. **工具 description 一律英文**，写清参数语义与返回结构；写操作工具必须带
   `destructiveHint=True` 注解。
2. 工具返回统一 `{"ok": bool, ...}` JSON 文本；错误也是结构化返回
   （`{"ok": false, "error": "...", "hint": "..."}`），不抛裸异常给客户端。
3. 所有路径操作必须过 `roots` realpath 包含性检查；shell 必须过 policy。
4. 状态只存 `~/.device-gateway/`（测试时 `DG_HOME` 环境变量可重定向，**测试
   必须用 DG_HOME 隔离**）。
5. 日志：structlog 或 logging 到 stderr；audit 独立 JSONL。
6. 每个里程碑交付 = 代码 + 测试 + 更新 README 对应节；`uv run pytest -q` 与
   `uv run ruff check` 必须绿。
7. 提交规范：`feat(m0): ...` / `fix(m1): ...`，一个里程碑内允许多次提交。
8. 不引入 DevSpace/OpenClaw 依赖；不引入 Web 框架（FastMCP 自带 starlette 够用）。

## 本地开发

```bash
cd ~/device-gateway
uv sync                                  # 装依赖
uv run dg init --dev                     # 用仓库 .dev/ 作 DG_HOME，不碰真实 HOME
DG_HOME=.dev uv run dg serve --port 7788
curl -s http://127.0.0.1:7788/healthz
uv run pytest -q && uv run ruff check
```

调试 MCP：`npx @modelcontextprotocol/inspector`（连 `http://127.0.0.1:7788/<secret>/mcp`，
dev 模式可 `DG_AUTH=disable` 跳过 OAuth 便于纯功能调试——生产禁用该开关）。

## 测试约定

- 单测：policy 表驱动、config 解析、job 状态机、roots 逃逸。
- 集成：起真实 server（随机端口 + DG_HOME=tmp），MCP client 走完整 OAuth
  （脚本模拟 DCR→authorize→token）后调工具。
- 涉及真实 `~/.agents/skills`、cua-driver 的标记 `@pytest.mark.live`，CI 跳过。

## 部署（M4）

- launchd：`dg install-launchd` 写 `~/Library/LaunchAgents/io.local.devicegateway.plist`
  （单 plist；隧道不在本机 launchd，见下），`KeepAlive` + `RunAtLoad` +
  `ThrottleInterval=10`，日志 `<DG_HOME>/logs/`；install/uninstall 幂等。
- 隧道：本机 quick tunnel 在当前网络（fake-IP TUN 代理）不可用；实际采用
  ECS 中继 `scripts/edge-tunnel.sh`（Mac ssh -R → ECS cloudflared →
  trycloudflare.com），`--set-base-url` 同步 `publicBaseUrl`。
- Gemini 重连：换隧道/域名后需在 Gemini 删除连接器重新添加（OAuth 按 origin）。
- 全部部署细节与已知限制：docs/DEPLOYMENT.md。

## 子 agent 协作流程

1. 每个里程碑一个新子 agent 会话，prompt 里给：DESIGN.md + REQUIREMENTS.md 对应
   节 + 本文档 + 上一里程碑的 git log 摘要。
2. 子 agent 交付后由主会话 CR（对照"硬性约定"8 条 + 验收标准），CR 不过打回。
3. 里程碑间不并行（M3 依赖 M0 的 app 骨架；M2 依赖 M1 的 spawn 工具函数）。
