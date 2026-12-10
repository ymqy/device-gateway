# DeviceGateway

Expose your Mac to Gemini (Web & Desktop "Cloud MCP") as one custom app = one
device: shell, surgical file tools, GUI (`cua-driver`), local coding agents
(`codex` / `opencode` / `claude` with Markdown profiles, session resume, git
worktrees, fan-in waits, and resumable AST-sandboxed workflows), skills, and
declaratively mounted stdio MCP servers — behind OAuth 2.1 + DCR on a single
Streamable HTTP endpoint.

- 设计：[docs/DESIGN.md](docs/DESIGN.md)
- 需求拆分：[docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)
- 开发指南：[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)
- 部署运维：[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- 冒烟用例：[docs/SMOKE.md](docs/SMOKE.md)

## Downloads & Auto-Build

每次推送到 `main` 分支（或手动触发 `Build & Release` 工作流）时，GitHub Actions（`macos-15`）会自动执行 `ruff check` + `pytest` 并构建打包最新产物，覆盖更新至滚动 [`latest` Release](https://github.com/ymqy/device-gateway/releases/tag/latest)，下载链接固定不变：

- **DMG 安装镜像（arm64）**：`https://github.com/ymqy/device-gateway/releases/download/latest/DeviceGateway-arm64.dmg`
- **App 压缩包（arm64）**：`https://github.com/ymqy/device-gateway/releases/download/latest/DeviceGateway-arm64.app.zip`
- **SHA256 校验文件**：`https://github.com/ymqy/device-gateway/releases/download/latest/SHA256SUMS.txt`

> 提示：CI 产物使用 ad-hoc 签名。首次从浏览器下载后若 macOS Gatekeeper 提示“已损坏”或无法打开，可执行一次清除隔离属性：
> ```sh
> xattr -dr com.apple.quarantine /Applications/DeviceGateway.app
> ```

## Quickstart (dev)

```bash
uv sync --offline
uv run dg init --dev          # creates .dev/{config.jsonc,config.schema.json,auth.json} + prints Owner password
DG_HOME=.dev uv run dg serve --port 7788
curl -s http://127.0.0.1:7788/healthz
uv run dg doctor              # verifies config, auth.json, trash, mounts, agents, profiles
uv run dg set-password        # rotate Owner password (interactive, --generate, or --stdin)
uv run pytest -q && uv run ruff check
```

## HTTP Endpoints

| Path | Auth | Purpose |
| :--- | :--- | :--- |
| `/<pathSecret>/mcp` | Bearer | MCP Streamable HTTP endpoint |
| `/<pathSecret>/audit` | Owner password cookie | Server-rendered activity & audit review page (today's JSONL timeline, jobs, workflows) |
| `/<pathSecret>/approve` | Owner password | OAuth browser approval page (5 failed attempts/min per-IP limit + cross-origin guard) |
| `/<pathSecret>/shots/<name>` | none (capability URL) | Read-only flat PNG/JPG drop-zone with 7-day retention |
| `/<pathSecret>/status` | loopback only | Local status snapshot for `dg status` (proxy headers rejected with 403) |
| `/healthz` | none | `{ok, deviceName, version}` |
| `/register`, `/authorize`, `/token`, `/revoke`, `/.well-known/*` | OAuth 2.1 | DCR, PKCE, refresh rotation, RFC 7009 revocation |

## Tools (21 native + 12 pinned `gui.*` = 33, plus unlimited `mount.call`)

| Tool | Purpose | Annotations |
| :--- | :--- | :--- |
| `device.info` | Device name, macOS version, uptime, disk, mount statuses, installed skills | read-only |
| `shell.exec` | Policy-gated bash command (default 60s timeout; `rm` routed via PATH shim to macOS Trash with Red/Yellow/Green zones & batch limit; hard-delete bypasses denied) | destructiveHint |
| `fs.read` | Read UTF-8 file(s) (full-disk read-only when `roots` is empty; `offset < 0` tails from EOF, `start_line`/`end_line` slices lines, `paths` batch-reads; credential/keychain dirs always off-limits) | read-only |
| `fs.write` / `fs.edit` | Write/append file with automatic SHA-256 pre-write snapshot; `fs.edit` surgically replaces unique `old_text` → `new_text` with indentation-adaptive fallback | destructiveHint |
| `fs.undo` | Restore a file or trashed item to its pre-change snapshot (new files move to Trash) | non-destructive |
| `fs.list` / `fs.search` | Directory listing (optional `depth` recursive tree skipping `.git`/cache/credential dirs); ripgrep/grep regex search excluding credential dirs | read-only |
| `mount.tools` / `mount.call` | Inspect all mounted MCP tools (including unpinned/advanced tools) & call any mounted tool over the shared backend | `tools`=read-only, `call`=destructive |
| `job.start` | Start async job (`agent="shell"` policy-gated shell, `codex`/`opencode`/`claude`, profile, or template; `mode`, `model`, `effort` model-native passthrough, `worktree`, `resume_job_id`, `request_id`, `output_schema`; auto-pins Git `refs/dg-snapshots/<job_id>`) | destructiveHint |
| `job.wait` | Wait (≤ 45s) for 1..16 jobs and return `{result, session_id, branch}` | read-only |
| `job.status` / `job.output` | Incremental poll with `next_check_seconds`, sanitized `progress`, `error_kind`/`hint`, structured `result`; incremental raw log | read-only |
| `job.cancel` / `job.list` | Kill process group; list recent jobs | cancel=destructive, list=read-only |
| `skill.list` / `skill.run` | List `SKILL.md` skills & `.md` agent profiles (or pass `name` to read full `SKILL.md` read-only); launch skill as a job | list=read-only, run=destructive |
| `workflow.run` | Run AST-sandboxed resumable workflow (`agent`, `parallel`, `pipeline`, `phase`, `shell`, `log`, `args`) | destructiveHint |
| `workflow.status` | Inspect steps/events (optional `wait_seconds`), or list recent runs | read-only |
| `workflow.cancel` | Cancel running workflow and active child jobs | destructiveHint |
| `gui.*` | Pinned `cua-driver` shortcuts (12 tools; remaining 48+ tools accessible via `mount.tools`/`mount.call`) | per source/override |

## Layered Architecture (`src/device_gateway/`)

`cli/` · `server/` → `tools/` · `mounts/` · `orchestration/` → `guard/` · `auth/` → `core/`.
All state lives under `DG_HOME` (default `~/.device-gateway/`): `config.jsonc`, `auth.json` (`scrypt`),
`gateway.db` (SQLite WAL), `audit/`, `snapshots/`, `jobs/logs/`, `shots/`, `libexec/`, `agents/`, `workflows/`, `worktrees/`.
