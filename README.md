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
restricted to allowed roots. M2 (jobs/skills) next.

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
| `device.info` | Device name, macOS version, uptime, disk, mounted servers | read-only |
| `shell.exec` | Run one bash command (pipes/`&&`/redirects), default 60 s timeout, stdout/stderr each capped at 64 KB; timeout kills the whole process group | destructiveHint |
| `fs.read` | Read a UTF-8 file inside `roots` (default cap 256 KB, `truncated` flag) | read-only |
| `fs.write` | Write/append a file inside `roots`, parent dirs auto-created | destructiveHint |
| `fs.list` | List a directory inside `roots` (`name`/`type`/`size_bytes`/`mtime`) | read-only |
| `fs.search` | ripgrep content search inside `roots` (grep fallback), ≤200 matches | read-only |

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

## Connect Gemini (once M4 ready)

```bash
cloudflared tunnel --url http://127.0.0.1:7788   # quick tunnel for testing
# set publicBaseUrl to the tunnel URL, restart dg serve
# Gemini Desktop → Customize → Connectors → + Custom → Cloud MCP
# URL: https://<tunnel-host>/<pathSecret>/mcp
```
