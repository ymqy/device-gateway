"""Owner approval page: the local HTML form behind GET /authorize.

The mcp SDK's /authorize endpoint validates the OAuth request and redirects here
with a one-shot ticket (see JsonOAuthProvider.authorize). The Owner types the
password from DG_HOME/auth.json; wrong passwords are rate limited (5 failures /
minute) and never mint a code. On success the browser is redirected to the
client's redirect_uri with ?code=...&state=...
"""

from __future__ import annotations

from html import escape

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .provider import ApproveError, JsonOAuthProvider

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeviceGateway - Approve connection</title>
<style>
 body {{ font-family: -apple-system, system-ui, sans-serif; background: #f5f5f7;
        display: flex; justify-content: center; padding-top: 12vh; }}
 .card {{ background: #fff; border-radius: 12px; padding: 32px 36px; width: 380px;
          box-shadow: 0 4px 24px rgba(0,0,0,.08); }}
 h1 {{ font-size: 18px; margin: 0 0 4px; }}
 p  {{ color: #555; font-size: 13px; margin: 0 0 20px; }}
 .err {{ background: #ffecec; color: #a11; border-radius: 8px; padding: 8px 12px;
         font-size: 13px; margin-bottom: 16px; }}
 input[type=password] {{ width: 100%; padding: 10px; font-size: 14px;
         border: 1px solid #ccc; border-radius: 8px; box-sizing: border-box; }}
 button {{ margin-top: 14px; width: 100%; padding: 10px; font-size: 14px; border: 0;
         border-radius: 8px; background: #0a6cff; color: #fff; cursor: pointer; }}
</style>
</head>
<body>
<div class="card">
  <h1>DeviceGateway</h1>
  <p>An MCP client is requesting access to this Mac.<br>Enter the Owner password to approve.</p>
  {error}
  <form method="post" action="">
    <input type="hidden" name="ticket" value="{ticket}">
    <input type="password" name="password" placeholder="Owner password" autofocus>
    <button type="submit">Approve</button>
  </form>
</div>
</body>
</html>
"""


def _page(ticket: str = "", error: str | None = None) -> str:
    err = f'<div class="err">{escape(error)}</div>' if error else ""
    return _PAGE.format(ticket=escape(ticket, quote=True), error=err)


def register_approval_page(
    server: MCPServer,
    provider: JsonOAuthProvider,
    path_secret: str,
) -> None:
    @server.custom_route(f"/{path_secret}/approve", methods=["GET", "POST"])
    async def approve(request: Request) -> Response:
        if request.method == "GET":
            ticket = request.query_params.get("ticket", "")
            return HTMLResponse(_page(ticket))

        form = await request.form()
        ticket = str(form.get("ticket") or "")
        password = str(form.get("password") or "")

        if not provider.limiter.allow():
            return HTMLResponse(
                _page(ticket, "Too many failed attempts. Wait a minute and try again."),
                status_code=429,
            )
        if not provider.check_password(password):
            provider.limiter.failure()
            return HTMLResponse(_page(ticket, "Incorrect Owner password."), status_code=401)
        try:
            redirect_url = await provider.approve(ticket)
        except ApproveError as exc:
            return HTMLResponse(_page(ticket, str(exc)), status_code=400)
        return RedirectResponse(redirect_url, status_code=302)
