"""Loopback-only admin page: approve client IPs, issue/revoke the token, rotate the path.

Bound to 127.0.0.1 and never forwarded by the tunnel. It still checks Host (DNS
rebinding), Origin and a per-process CSRF token on every change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import html
import secrets
from typing import Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from .bridge_state import BridgeState

GRANT_TTLS = {"1h": 3600, "8h": 8 * 3600, "24h": 86400, "forever": None}
TOKEN_TTLS = {"1d": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
_TTL_LABELS = {"1h": "1 小时", "8h": "8 小时", "24h": "24 小时", "forever": "直到撤销"}
_TOKEN_LABELS = {"1d": "1 天", "7d": "7 天", "30d": "30 天"}


@dataclass(frozen=True)
class AdminContext:
    state: BridgeState
    admin_port: int
    public_host: str | None
    csrf: str
    clock: Callable[[], float]


def _when(stamp: float | None) -> str:
    return "直到撤销" if stamp is None else datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M:%S")


def endpoint_url(ctx: AdminContext) -> str:
    host = ctx.public_host or "<公网域名>"
    return f"https://{host}/{ctx.state.secret_path}/mcp"


def gpt_prompt(ctx: AdminContext, token: str) -> str:
    return (
        "你可以用代码（curl 或 Python，不要用浏览器）调用我电脑上的 MCP 服务。\n"
        f"地址：{endpoint_url(ctx)}\n"
        "每个请求都是 POST，带这些请求头：\n"
        f"  Authorization: Bearer {token}\n"
        "  Content-Type: application/json\n"
        "  Accept: application/json, text/event-stream\n"
        "服务是无状态的，每个请求独立，不需要保存会话。\n"
        '列出工具：{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        '调用工具：{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"工具名","arguments":{}}}\n'
        "先列出工具并读懂每个工具的参数说明，再按我的要求调用。\n"
        "如果返回 403 且 error 是 ip_not_authorized，把返回里的 ip 告诉我，等我批准后再重试；不要换别的办法绕过。"
    )


def _form(ctx: AdminContext, action: str, label: str, fields: dict[str, str] | None = None, extra: str = "") -> str:
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in {"csrf": ctx.csrf, **(fields or {})}.items()
    )
    return f'<form method="post" action="{action}" style="display:inline">{hidden}{extra}<button>{label}</button></form>'


def _ttl_select(options: dict[str, str], default: str) -> str:
    items = "".join(
        f'<option value="{k}"{" selected" if k == default else ""}>{v}</option>' for k, v in options.items()
    )
    return f'<select name="ttl">{items}</select> '


def render_page(ctx: AdminContext, *, message: str = "", issued: str | None = None, refresh: bool = False) -> str:
    snap = ctx.state.snapshot()
    token = ctx.state.token_status()
    if not token["configured"]:
        token_line = "<b style='color:#b00'>未生成</b>（所有请求都会被拒绝）"
    elif token["expired"]:
        token_line = f"<b style='color:#b00'>已过期</b>（{_when(token['expires_at'])}）"
    else:
        token_line = f"有效，到期 {_when(token['expires_at'])}"
    pending_rows = "".join(
        f"<tr><td><code>{html.escape(p['ip'])}</code></td><td>{_when(p['last_seen'])}</td><td>{p['count']}</td>"
        f"<td>{'正确' if p['token'] == 'ok' else html.escape(p['token'])}</td>"
        f"<td>{_form(ctx, '/grant', '批准', {'network': p['ip']}, _ttl_select(_TTL_LABELS, '8h'))}</td></tr>"
        for p in snap["pending"]
    ) or "<tr><td colspan=5>暂无</td></tr>"
    grant_rows = "".join(
        f"<tr><td><code>{html.escape(g['network'])}</code></td><td>{_when(g['expires_at'])}</td>"
        f"<td>{html.escape(g['note'])}</td><td>{_form(ctx, '/revoke', '撤销', {'network': g['network']})}</td></tr>"
        for g in snap["grants"]
    ) or "<tr><td colspan=4>暂无（所有 IP 都会被拒绝）</td></tr>"
    issued_block = ""
    if issued:
        issued_block = (
            "<div class=box><h3>新密钥（只显示这一次，关掉页面就看不到了）</h3>"
            f"<pre>{html.escape(issued)}</pre><h3>发给 GPT 的提示词</h3>"
            f"<pre>{html.escape(gpt_prompt(ctx, issued))}</pre></div>"
        )
    notice = f"<p class=msg>{html.escape(message)}</p>" if message else ""
    return f"""<!doctype html><html lang=zh><head><meta charset=utf-8><title>tc 网页桥接</title>
{"<meta http-equiv=refresh content=15>" if refresh else ""}
<style>body{{font:14px system-ui;margin:24px;max-width:960px}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #ccc;padding:4px 8px;text-align:left}}pre{{background:#f4f4f4;padding:8px;white-space:pre-wrap;word-break:break-all}}
.box{{border:2px solid #c80;padding:8px 12px;margin:12px 0}}.msg{{background:#eef;padding:6px}}</style></head><body>
<h1>tc 网页桥接</h1>{notice}{issued_block}
<p>公网地址：<code>{html.escape(endpoint_url(ctx))}</code></p>
<h2>待批准的 IP</h2><p>未授权 IP 的访问记录（保留 1 小时）。"密钥"列显示对方带的密钥对不对。</p>
<table><tr><th>IP</th><th>最近一次</th><th>次数</th><th>密钥</th><th>操作</th></tr>{pending_rows}</table>
<p>{_form(ctx, '/pending/clear', '清空列表')}</p>
<h2>已授权</h2><table><tr><th>IP / 网段</th><th>到期</th><th>备注</th><th></th></tr>{grant_rows}</table>
<p>{_form(ctx, '/grant', '手动添加', {}, '<input name=network placeholder="IP 或 CIDR"> <input name=note placeholder="备注"> ' + _ttl_select(_TTL_LABELS, '8h'))}
{_form(ctx, '/revoke-all', '全部撤销')}</p>
<h2>密钥</h2><p>状态：{token_line}</p>
<p>{_form(ctx, '/token', '生成新密钥（旧的立即失效）', {}, _ttl_select(_TOKEN_LABELS, '7d'))} {_form(ctx, '/token/revoke', '作废密钥')}</p>
<h2>地址</h2><p>{_form(ctx, '/path/rotate', '更换随机路径（旧地址立即失效）')}</p>
</body></html>"""


def _host_ok(ctx: AdminContext, request: Request) -> bool:
    return request.headers.get("host", "") in {f"127.0.0.1:{ctx.admin_port}", f"localhost:{ctx.admin_port}"}


def _origin_ok(ctx: AdminContext, request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin == "null":
        # Some browsers hide the origin of a same-page form post; Fetch Metadata still proves it.
        return request.headers.get("sec-fetch-site") == "same-origin"
    return origin is None or origin in {f"http://127.0.0.1:{ctx.admin_port}", f"http://localhost:{ctx.admin_port}"}


def build_admin_app(state: BridgeState, *, admin_port: int, public_host: str | None, clock=None) -> Starlette:
    import time
    ctx = AdminContext(state, admin_port, public_host, secrets.token_urlsafe(24), clock or time.time)

    def page(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status, headers={
            "cache-control": "no-store", "x-frame-options": "DENY", "referrer-policy": "same-origin",
            "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
        })

    async def index(request: Request) -> Response:
        if not _host_ok(ctx, request):
            return PlainTextResponse("bad host", 421)
        return page(render_page(ctx, refresh=True))

    async def mutate(request: Request) -> Response:
        if not _host_ok(ctx, request) or not _origin_ok(ctx, request):
            return PlainTextResponse("forbidden", 403)
        form = await request.form()
        if not secrets.compare_digest(str(form.get("csrf", "")), ctx.csrf):
            return PlainTextResponse("csrf", 403)
        action = request.url.path
        try:
            if action == "/grant":
                ttl_key = str(form.get("ttl", "8h"))
                if ttl_key not in GRANT_TTLS:
                    raise ValueError("Unknown lifetime")
                state.grant(str(form.get("network", "")), GRANT_TTLS[ttl_key], str(form.get("note", "")))
                return RedirectResponse("/", 303)
            if action == "/revoke":
                state.revoke_grant(str(form.get("network", "")))
                return RedirectResponse("/", 303)
            if action == "/revoke-all":
                state.revoke_all_grants()
                return RedirectResponse("/", 303)
            if action == "/pending/clear":
                state.clear_pending()
                return RedirectResponse("/", 303)
            if action == "/token":
                ttl_key = str(form.get("ttl", "7d"))
                if ttl_key not in TOKEN_TTLS:
                    raise ValueError("Unknown lifetime")
                token = state.issue_token(TOKEN_TTLS[ttl_key])
                return page(render_page(ctx, message=f"已生成新密钥，有效期 {_TOKEN_LABELS[ttl_key]}", issued=token))
            if action == "/token/revoke":
                state.revoke_token()
                return RedirectResponse("/", 303)
            if action == "/path/rotate":
                state.rotate_path()
                return RedirectResponse("/", 303)
        except ValueError as exc:
            return page(render_page(ctx, message=f"操作失败：{exc}"), 400)
        return PlainTextResponse("not found", 404)

    paths = ["/grant", "/revoke", "/revoke-all", "/pending/clear", "/token", "/token/revoke", "/path/rotate"]
    routes = [Route("/", index, methods=["GET"]), *(Route(p, mutate, methods=["POST"]) for p in paths)]
    return Starlette(routes=routes)
