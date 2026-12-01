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
page + refresh + revoke), audit JSONL, `device.info`. M1 (shell/fs/policy) next.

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

M0 tools: `device.info` (device name, macOS version, uptime, disk, mounts).
Every `tools/call` is audited to `<DG_HOME>/audit/YYYY-MM-DD.jsonl`.

State lives in `DG_HOME` (default `~/.device-gateway`; `DG_CONFIG` overrides the
config path). `DG_AUTH=disable` skips OAuth for debugging only.

## Connect Gemini (once M4 ready)

```bash
cloudflared tunnel --url http://127.0.0.1:7788   # quick tunnel for testing
# set publicBaseUrl to the tunnel URL, restart dg serve
# Gemini Desktop → Customize → Connectors → + Custom → Cloud MCP
# URL: https://<tunnel-host>/<pathSecret>/mcp
```
