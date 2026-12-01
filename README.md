# DeviceGateway

Expose your Mac to Gemini (Web & Desktop "Cloud MCP") as one custom app = one
device. Shell, files, GUI (cua-driver), local coding agents (opencode/claude/
codex) as async jobs, skills, and declaratively mounted stdio MCP servers —
behind OAuth 2.1 + DCR on a single Streamable HTTP endpoint.

- 设计：[docs/DESIGN.md](docs/DESIGN.md)
- 需求拆分：[docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)
- 开发指南：[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)
- 冒烟用例：[docs/SMOKE.md](docs/SMOKE.md)

## Status

Milestones M0–M4, see REQUIREMENTS.md. **M0 done**: project skeleton, config,
`dg init`, Streamable HTTP MCP server, OAuth 2.1 (DCR + Owner-password approval
page + refresh + revoke), audit JSONL, `device.info`. **M1 done**: `shell.exec`
with the policy engine (deny table + `rm` → `trash` rewrite) and `fs.*` tools
restricted to allowed roots. **M2 done**: async `job.*` agent jobs (detached
processes + SQLite store + queueing) and `skill.*` over local SKILL.md dirs.
**M3 done**: mounted stdio MCP servers (`mounts.*` config, long-lived shared
session, whitelist, auto-restart with backoff) with `gui.*` = cua-driver as the
default mount. **M4 deployment part done**: `dg install-launchd` /
`uninstall-launchd` / `status`, `scripts/edge-tunnel.sh` (ECS relay) and
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); public tunnel + Gemini E2E in
progress.

## Quickstart (dev)

```bash
uv sync
uv run dg init --dev          # writes .dev/{config.jsonc,auth.json}; prints Owner password
DG_HOME=.dev uv run dg serve --port 7788
curl -s http://127.0.0.1:7788/healthz
uv run pytest -q && uv run ruff check
```

M0 endpoints (all URLs derive from `publicBaseUrl` in the config):

| Path | Auth | Purpose |
|---|---|---|
| `/<pathSecret>/mcp` | Bearer | MCP Streamable HTTP endpoint |
| `/healthz` | none | `{ok, deviceName, version}` |
| `/register` | none | OAuth DCR (RFC 7591) |
| `/authorize` | none | validates request → redirects to approval page |
| `/<pathSecret>/approve` | Owner password | local HTML form; 5 failed attempts/min limit |
| `/token` `/revoke` | client | authorization_code + PKCE, refresh_token rotation, RFC 7009 |
| `/.well-known/oauth-authorization-server` | none | AS metadata |
| `/.well-known/oauth-protected-resource/<pathSecret>/mcp` | none | PRM (RFC 9728), target of the 401 `WWW-Authenticate` |

## Tools

| Tool | Purpose | Annotations |
|---|---|---|
| `device.info` | Device name, macOS version, uptime, disk, mount statuses (`{name, status, toolCount}`) | read-only |
| `shell.exec` | Run one bash command (pipes/`&&`/redirects), default 60 s timeout, stdout/stderr each capped at 64 KB; timeout kills the whole process group | destructiveHint |
| `fs.read` | Read a UTF-8 file inside `roots` (default cap 256 KB, `truncated` flag) | read-only |
| `fs.write` | Write/append a file inside `roots`, parent dirs auto-created | destructiveHint |
| `fs.list` | List a directory inside `roots` (`name`/`type`/`size_bytes`/`mtime`) | read-only |
| `fs.search` | ripgrep content search inside `roots` (grep fallback), ≤200 matches | read-only |
| `job.start` | Start an async agent job (`agent`, `prompt`, `cwd?`, `skill?`); returns `{job_id, log_path, state}` immediately, `queued`+`queued_behind` past the concurrency limit | destructiveHint |
| `job.status` | State + incremental `new_output` via `cursor` (≤8 KB) + `next_check_seconds` (20 while running, 0 once terminal) | read-only |
| `job.output` | Full log output incrementally from `cursor` (≤64 KB/call, `eof` flag) | read-only |
| `job.cancel` | Kill the job's whole process group (queued jobs are dropped) | destructiveHint |
| `job.list` | Recent jobs, newest first (`limit`, default 20) | read-only |
| `skill.list` | Scan `skillsDirs` (default `~/.agents/skills`), parse SKILL.md frontmatter | read-only |
| `skill.run` | Run a skill as a job: prompt = SKILL.md + `## User request` + args | destructiveHint |
| `gui.*` | Mounted cua-driver subset (12 tools: `list_apps` `list_windows` `launch_app` `get_window_state` `get_desktop_state` `click` `type_text` `press_key` `scroll` `set_value` `run_steps` `kill_app`); annotations/schemas per source server | per source tool |

## Mounted MCP servers (M3)

Any local stdio MCP server can be mounted declaratively; the default config
mounts `gui` = `cua-driver mcp`:

```jsonc
"mounts": {
  "gui": {
    "command": "cua-driver",
    "args": ["mcp"],
    "env": {},                       // merged over the safe default env
    "tools": ["list_windows", ...],  // whitelist; empty/omitted = all tools
    "enabled": true                  // false parks the mount (status: disabled)
  }
}
```

- The gateway spawns each command at startup as a **long-lived stdio MCP
  client with one shared session** (never per-request spawns — GUI session
  state would be lost) and merges its whitelisted tools into the tool surface
  as `<prefix>.<tool>` (e.g. `gui.list_windows`). Source description (with a
  `[mounted from <prefix>]` header line), title, annotations and input/output
  schemas pass through; calls forward verbatim, serialized on the single
  session (GUI ordering).
- Crash recovery: a dead child is respawned with exponential backoff
  (1s → 2s → 4s → … capped at 60s). The tool table stays registered across
  the gap; calls then return `{ok:false, error:"mount <prefix> is
  restarting", hint}` (a structured tool error, never a 500). `device.info`
  reports per-mount `status: connected|restarting|failed|disabled` plus
  `toolCount`. Gateway shutdown terminates the children.

`job.*` implements the async protocol (DESIGN.md §5.2): the agent CLI template
(built-in `opencode run {prompt}` / `codex exec {prompt}` / `claude -p
{prompt}`, overridable via config `agents`) is spawned detached
(`start_new_session=True`) with output streamed to `<DG_HOME>/jobs/logs/<id>.log`
and state in `<DG_HOME>/jobs.db` — jobs survive gateway restarts (a restart
re-probes pids and reads the recorded exit code to fix up state, and queued
jobs are re-dispatched). State machine `queued → running → done|failed|cancelled`;
at most `jobs.maxConcurrent` (default 2) run at once, the rest queue FIFO. A
missing agent CLI (e.g. `claude` not installed) is a structured error, not a
crash.

`shell.exec` is gated by the policy engine (`src/device_gateway/policy.py`):
a deny table (`sudo`, `dd`, `mkfs`, `diskutil`, `shutdown`, `reboot`, `killall`,
`launchctl`, `git clean -f`, `brew uninstall`, recursive `chmod`/`chown` on root
paths, `rm` on root paths; checked per pipe/`&&`/`;` segment, plus extra
`policy.deny` regexes) returns `{ok:false, error:"denied by policy", reason,
hint}` without executing, and `rm` is rewritten to `trash` (macOS Trash) unless
`policy.rewriteRmToTrash=false`; a missing `trash` CLI makes `rm` denied with an
install hint. `fs.*` paths must resolve (realpath) inside `roots` (default: the
home directory); violations are structured denials.

Every `tools/call` is audited to `<DG_HOME>/audit/YYYY-MM-DD.jsonl` (shell
commands: word count only unless `logging.shellCommands=true`).

State lives in `DG_HOME` (default `~/.device-gateway`; `DG_CONFIG` overrides the
config path). `DG_AUTH=disable` skips OAuth for debugging only.

## Deploy (M4)

```bash
uv run dg install-launchd [--port N]   # KeepAlive LaunchAgent io.local.devicegateway
uv run dg status                       # healthz + mount statuses (reuses a live token)
uv run dg uninstall-launchd            # bootout + delete plist (idempotent)

scripts/edge-tunnel.sh start [--set-base-url]  # ECS relay -> trycloudflare URL
scripts/edge-tunnel.sh url | status | stop
```

The local cloudflared quick tunnel is unusable on this network (fake-IP TUN
proxy breaks QUIC/HTTP/2 to the Cloudflare edge), so the edge runs on an Aliyun
ECS: `Mac --ssh -R--> ECS --cloudflared--> https://<random>.trycloudflare.com`.
Topology, launchd details, ECS components and known limits:
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Connect Gemini

```bash
scripts/edge-tunnel.sh start --set-base-url   # prints the current tunnel URL
# Gemini Desktop → Customize → Connectors → + Custom → Cloud MCP
# URL: https://<tunnel-host>/<pathSecret>/mcp
# quick-tunnel URLs drift on restart: re-run the command above, then re-add the
# connector in Gemini (OAuth is per origin)
```
