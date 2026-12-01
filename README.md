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

Milestones M0–M4, see REQUIREMENTS.md. Current: M0 in development.

## Quickstart (dev)

```bash
uv sync
uv run dg init --dev
DG_HOME=.dev uv run dg serve --port 7788
curl -s http://127.0.0.1:7788/healthz
```

## Connect Gemini (once M4 ready)

```bash
cloudflared tunnel --url http://127.0.0.1:7788   # quick tunnel for testing
# Gemini Desktop → Customize → Connectors → + Custom → Cloud MCP
# URL: https://<tunnel-host>/<pathSecret>/mcp
```
