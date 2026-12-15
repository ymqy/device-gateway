# DeviceGateway

Expose your Mac to Gemini (Web & Desktop "Cloud MCP") as one custom app = one
device: shell, surgical file tools, GUI (`LCU`), local coding agents
(`codex` / `opencode` / `claude` with Markdown profiles, session resume, git
worktrees, fan-in waits, and resumable AST-sandboxed workflows), skills, and
declaratively mounted stdio MCP servers — behind OAuth 2.1 + DCR on a single
Streamable HTTP endpoint.

- 设计：[docs/DESIGN.md](docs/DESIGN.md)
- 需求拆分：[docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)
- 开发指南：[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)
- 部署运维：[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- 冒烟用例：[docs/SMOKE.md](docs/SMOKE.md)

## Downloads & Quickstart

### Option A — Prebuilt macOS App (arm64, recommended)

Every push to `main` (or manual `Build & Release` dispatch) runs `ruff check` + `pytest` on `macos-15` and updates the rolling [`latest` Release](https://github.com/ymqy/device-gateway/releases/tag/latest) with fixed download URLs:

- **DMG Installer (arm64)**: `https://github.com/ymqy/device-gateway/releases/download/latest/DeviceGateway-arm64.dmg`
- **App Archive (arm64)**: `https://github.com/ymqy/device-gateway/releases/download/latest/DeviceGateway-arm64.app.zip`
- **SHA256 Checksums**: `https://github.com/ymqy/device-gateway/releases/download/latest/SHA256SUMS.txt`

1. Install [`uv`](https://docs.astral.sh/uv/) on your Mac (`brew install uv`), download `.dmg` (or `.app.zip`), and drag `DeviceGateway.app` into `/Applications`.
2. Since CI builds are ad-hoc signed, clear the macOS Gatekeeper quarantine attribute once before opening:
   ```sh
   xattr -dr com.apple.quarantine /Applications/DeviceGateway.app
   ```
3. Launch `DeviceGateway.app`. In **Bundled Mode**, it automatically creates an isolated runtime under `~/.device-gateway/runtime` via `uv`, generates initial `config.jsonc` and Owner password, and provides a native Menu Bar controller (see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) to expose `127.0.0.1:7788` via Cloudflare named tunnel).

### Option B — Run from source (dev)

```bash
uv sync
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
| `/<pathSecret>/audit` | Owner password cookie | Server-rendered activity, audit review & online per-directory permissions (`none` / `read` / `read_write`) page |
| `/<pathSecret>/approve` | Owner password | OAuth browser approval page (5 failed attempts/min per-IP limit + cross-origin guard) |
| `/<pathSecret>/shots/<name>` | none (capability URL) | Read-only flat PNG/JPG drop-zone with 7-day retention |
| `/<pathSecret>/status` | loopback only | Local status snapshot for `dg status` (proxy headers rejected with 403) |
| `/healthz` | none | `{ok, deviceName, version}` |
| `/register`, `/authorize`, `/token`, `/revoke`, `/.well-known/*` | OAuth 2.1 | DCR, PKCE, refresh rotation, RFC 7009 revocation |

## Tools (21 native + 2 pinned LCU `gui.*` = 23, plus unlimited `mount.call`)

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
| `gui.*` | Pinned LCU (`lcu mcp`) shortcuts (`gui.js`, `gui.js_reset`; auto-resets after 5 min idle; per-app Touch ID approval via `lcu apps allow`) | per source/override |

## Layered Architecture (`src/device_gateway/`)

`cli/` · `server/` → `tools/` · `mounts/` · `orchestration/` → `guard/` · `auth/` → `core/`.
All state lives under `DG_HOME` (default `~/.device-gateway/`): `config.jsonc`, `auth.json` (`scrypt`),
`gateway.db` (SQLite WAL), `audit/`, `snapshots/`, `jobs/logs/`, `shots/`, `libexec/`, `agents/`, `workflows/`, `worktrees/`.

## Security Notice

- Always set a strong **Owner password** (`dg set-password`) and a high-entropy random `pathSecret` before exposing the gateway over a tunnel.
- Never commit or share anything under `~/.device-gateway/` (`auth.json`, `gateway.db`, `config.jsonc`, `audit/`).
- Shell/filesystem guardrails and snapshots are defense-in-depth; exposing a workstation via an MCP endpoint carries inherent operational risk and is at the user's own discretion.

## License

[MIT License](LICENSE) — Copyright (c) 2026 ymqy
