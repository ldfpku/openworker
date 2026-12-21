"""FastAPI app — OpenAI-compatible endpoint + WS session API + REST.

The control plane every surface (GUI/IDE/messaging) rides on. The WS carries the engine
event stream and the approval channel; `/v1/chat/completions` is the OpenAI-compatible
proxy so any OpenAI-format client can use the runtime as a backend.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logger = logging.getLogger("coworker.server")

# Origins allowed to talk to the local sidecar. It binds to 127.0.0.1, but a page in the
# user's own browser can still reach loopback — so without an origin gate, any website they
# visit could read `GET /v1/sessions` (CORS was `*`) and drive a session over the WS (which
# CORS never covers) into shell/file tools. We pin to the desktop webview's own origins
# (`tauri://localhost`, Windows' `http(s)://tauri.localhost`) and localhost dev/browser
# builds. Requests with NO Origin header (curl, native clients, tests, server-to-server) are
# allowed — the gate targets browsers, which always attach an unforgeable Origin.
_ALLOWED_ORIGIN_RE = re.compile(
    r"^(tauri://localhost"
    r"|https?://localhost(:\d+)?"
    r"|https?://127\.0\.0\.1(:\d+)?"
    r"|https?://tauri\.localhost)$"
)


def _origin_allowed(origin: str | None) -> bool:
    """True if a browser Origin may use the API. Missing Origin (non-browser) passes."""
    return origin is None or bool(_ALLOWED_ORIGIN_RE.match(origin))


# Caps on inbound WebSocket traffic. The loopback socket is unauthenticated (any local
# process can reach it), so bound frames, messages, and per-connection request rate before
# building model content or starting a turn.
_WS_MAX_FRAME_BYTES = 16 * 1024 * 1024
_WS_RATE_LIMIT_COUNT = 30
_WS_RATE_LIMIT_WINDOW_SECONDS = 10.0
_MAX_MESSAGE_TEXT_CHARS = 200_000

# 2026-10-26 (状态显示错误报告, session 432e97a2-22b): the socket is accepted BEFORE the
# connect preparation (retarget + prepare_mcp_tools + engine rebuild) runs, and `ready` is
# only sent when that preparation finishes. Uncapped, one hanging MCP stdio handshake or a
# stalled engine rebuild left the socket open-but-unready for minutes: the GUI believed it
# was connected, received no snapshot and no events, and a still-running turn looked to the
# user like it had ended or deadlocked. Cap the window so the client gets an explicit
# failure instead of an indefinite limbo (the GUI now also auto-reconnects on any drop).
_CONNECT_PREPARE_TIMEOUT_SECONDS = 120.0


class _ConnectFailure(Exception):
    """Connect preparation refused on purpose; the message IS the user-facing notice."""
_MAX_ATTACHMENTS_BYTES = 15_000_000  # leaves JSON overhead below the 16 MiB frame cap

# A connect slower than this gets its phase breakdown at INFO, not just DEBUG. The owner
# reports "several seconds" to open a session on their machine and the cause is not
# reproducible here (audit 2026-09-13) — this is how the phase that actually costs the
# time (MCP startup vs. the engine build's git spawns) gets named from their logs.
_SLOW_CONNECT_SECONDS = 0.5


def _log_connect_timing(
    session_id: str, t0: float, t1: float, t2: float, t3: float
) -> None:
    """Phase breakdown of the WS connect sequence: retarget → prepare_mcp → get_engine."""
    total = t3 - t0
    detail = (
        "%s took %.0f ms "
        "(retarget %.0f ms, prepare_mcp %.0f ms, get_engine %.0f ms)"
    )
    args = (
        session_id,
        total * 1000,
        (t1 - t0) * 1000,
        (t2 - t1) * 1000,
        (t3 - t2) * 1000,
    )
    logger.debug("session connect " + detail, *args)
    if total > _SLOW_CONNECT_SECONDS:
        logger.info("session connect slow — " + detail, *args)


def _json_value_size(value: Any) -> int:
    """Conservative UTF-8 size of parsed JSON without allocating another giant string."""
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return sum(_json_value_size(k) + _json_value_size(v) for k, v in value.items())
    if isinstance(value, list):
        return sum(_json_value_size(v) for v in value)
    return 8  # numbers, booleans, null, separators


# Brand colors for the connector badge riding the ✓ (UX-DECISIONS §30). The GUI owns the
# real logos; this page must render offline with zero assets, so a colored initial stands in.
_BRAND_COLORS = {
    "slack": "#4A154B",
    "github": "#24292f",
    "hubspot": "#ff7a59",
    "gmail": "#ea4335",
    "google_calendar": "#4285f4",
}


def _browser_page(
    title: str,
    detail: str,
    *,
    ok: bool = True,
    error: str = "",
    connector: str = "",
    company: bool = False,
) -> str:
    """The page shown in the user's browser at the end of a loopback flow (sign-in or
    connector callback) — one branded card (UX-DECISIONS §30): OCW mark, ok/fail icon
    (the connector's initial rides the ✓), the friendly detail, and the raw error
    preserved on failures (it's the debugging breadcrumb). Inline CSS, light/dark via
    prefers-color-scheme, no external assets — it must render offline.

    `company=True` swaps the smjworker wordmark for the SMJ one. Used by the Gemini-relay
    sign-in landing, which is the tail of a flow that started on the company's own Cloudflare
    Access page — seeing a different brand at the finish line reads as a wrong turn. The
    marks are inlined (coworker/brand_assets.py) to keep the offline promise above.
    """
    import html as _html

    badge = ""
    if ok and connector:
        color = _BRAND_COLORS.get(connector, "#3670b2")
        initial = _html.escape((connector[:1] or "?").upper())
        badge = f'<span class="mini" style="background:{color}">{initial}</span>'
    icon = (
        f'<div class="ico ok">✓{badge}</div>' if ok else '<div class="ico bad">✕</div>'
    )
    if company:
        from ..brand_assets import LOGO_DARK_DATA_URI, LOGO_LIGHT_DATA_URI

        # Both variants ship and CSS picks one. A <picture> media source only re-evaluates
        # on load, so flipping the OS theme with the page already open left the white-text
        # wordmark sitting on a now-white card.
        mark = (
            '<div class="mark">'
            f'<img class="lt" src="{LOGO_LIGHT_DATA_URI}" alt="SMJ">'
            f'<img class="dk" src="{LOGO_DARK_DATA_URI}" alt="">'
            "</div>"
        )
    else:
        mark = '<div class="mark"><i></i>smjworker</div>'

    err = f'<div class="err">{_html.escape(error)}</div>' if error else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{_html.escape(title)} — smjworker</title><style>"
        ":root{--paper:#f6f5f2;--panel:#fff;--line:#e4e2dc;--ink:#2c2c2a;--muted:#6f6e68;"
        "--faint:#a3a19a;--accent:#3670b2;--ok:#2e7d4f;--ok-soft:#e3f2e9;--bad:#b3423a;"
        "--bad-soft:#f8e7e5}"
        "@media(prefers-color-scheme:dark){:root{--paper:#191918;--panel:#232322;"
        "--line:#373633;--ink:#e8e6e1;--muted:#9d9b94;--faint:#6b6a64;--accent:#6ba3dd;"
        "--ok:#5cb884;--ok-soft:#20362a;--bad:#d97b74;--bad-soft:#3a2422}}"
        "body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;"
        "justify-content:center;gap:18px;background:var(--paper);color:var(--ink);"
        'font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;padding:24px}'
        ".card{background:var(--panel);border:1px solid var(--line);border-radius:16px;"
        "padding:34px 32px 28px;max-width:320px;width:100%;text-align:center;"
        "box-shadow:0 10px 30px rgba(0,0,0,.06);box-sizing:border-box}"
        ".mark{display:flex;align-items:center;justify-content:center;gap:7px;margin-bottom:22px;"
        "font-size:13px;font-weight:650}"
        ".mark i{width:20px;height:20px;border-radius:6px;background:var(--accent);"
        "display:inline-block;position:relative}"
        ".mark img{height:24px;width:auto;display:block;margin:0 auto}"
        ".mark .dk{display:none}"
        "@media(prefers-color-scheme:dark){.mark .lt{display:none}"
        ".mark .dk{display:block}}"
        ".mark i::after{content:'';position:absolute;inset:5px;border-radius:2px;"
        "background:conic-gradient(from 0deg,#fff 0 25%,transparent 0 50%,#fff 0 75%,transparent 0)}"
        ".ico{width:52px;height:52px;border-radius:50%;margin:0 auto 14px;display:flex;"
        "align-items:center;justify-content:center;font-size:24px;position:relative}"
        ".ico.ok{background:var(--ok-soft);color:var(--ok)}"
        ".ico.bad{background:var(--bad-soft);color:var(--bad)}"
        ".mini{position:absolute;right:-3px;bottom:-3px;width:22px;height:22px;border-radius:7px;"
        "display:flex;align-items:center;justify-content:center;color:#fff;font-size:10px;"
        "font-weight:700;border:2px solid var(--panel)}"
        "h1{font-size:17px;font-weight:650;margin:0 0 6px;letter-spacing:-.01em}"
        "p{font-size:12.5px;color:var(--muted);margin:0}"
        ".err{font-size:11.5px;color:var(--bad);background:var(--bad-soft);border-radius:8px;"
        "padding:7px 10px;margin-top:12px;text-align:left;word-break:break-word}"
        ".foot{font-size:10.5px;color:var(--faint)}"
        "</style></head><body>"
        f'<div class="card">{mark}'
        f"{icon}<h1>{_html.escape(title)}</h1><p>{_html.escape(detail)}</p>{err}</div>"
        # Platform read at render time — this line used to say "on your Mac" unconditionally,
        # which is simply false on the Windows builds this ships to.
        f'<div class="foot">{_html.escape(_local_host_label())}</div>'
        "</body></html>"
    )


def _local_host_label() -> str:
    """Footer line for the loopback pages: whose machine actually served this."""
    import sys as _sys

    system = {"darwin": "Mac", "win32": "PC"}.get(_sys.platform, "computer")
    return f"Served locally by smjworker on your {system}"


def _connector_title(name: str) -> str:
    """Display name for the loopback page — 'Slack connected', never 'slack connected'."""
    from ..connectors.descriptors import get_descriptor

    d = get_descriptor(name)
    return d.title if d else (name[:1].upper() + name[1:])


_CONNECT_FAILED_DETAIL = (
    "Something went wrong finishing this connection. "
    "Close this tab and try again from smjworker."
)

from .. import __version__
from ..attachments import (
    MAX_ATTACHMENTS as _MAX_ATTACHMENTS,
    MAX_IMAGE_CHARS,
    MAX_PDF_CHARS,
    MAX_TEXT_CHARS,
    build_user_content,
)
from ..attachment_workspace import materialize_pdf_attachments
from ..engine import PREFLIGHT_ID_PREFIX, ApprovalOutcome
from ..inbox import VIS_INBOX, VIS_INLINE, args_preview
from ..library import register_library_routes
from ..permissions import Mode
from ..providers import AssistantTurn
from .. import toolchain
from ..teams.model import AuthorityError as TeamsAuthorityError
from ..teams.model import BoardError as TeamsBoardError
from ..teams.model import BoardNotFoundError as TeamsBoardNotFoundError
from .manager import SessionManager


def create_app(manager: SessionManager) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            live = (
                await manager.start_gateway()
            )  # start messaging listeners (if configured)
            if live:
                print(f"[coworker] messaging gateway live: {', '.join(live)}")
        except Exception:  # never let a bad connector stop the server
            import traceback

            traceback.print_exc()
        try:
            # Background pulls of every configured provider's live model list, so the
            # composer picker and Settings ▸ Models are current before anyone opens them
            # (each is a daemon thread; nothing here waits on the network).
            warming = manager.warm_model_catalogs()
            if warming:
                print(f"[coworker] model catalogs refreshing: {', '.join(warming)}")
        except Exception:  # best-effort cache warm-up — never a reason not to start
            import traceback

            traceback.print_exc()
        yield
        await manager.aclose()  # stop gateway + close MCP connections on shutdown

    app = FastAPI(title="coworker", version="0.0.0", lifespan=lifespan)
    api_token = os.environ.get("COWORKER_API_TOKEN", "")
    tokenless_paths = {
        "/v1/health",
        "/auth/callback",
        "/mcp/oauth/callback",
        "/oauth/callback",
        "/relay/callback",
    }

    def _request_authenticated(request: Request) -> bool:
        provided = request.headers.get("x-openworker-token", "")
        return bool(
            api_token
            and provided
            and secrets.compare_digest(provided, api_token)
        )

    def _websocket_authenticated(ws: WebSocket) -> bool:
        if not api_token:
            return True
        protocols = {
            part.strip()
            for part in ws.headers.get("sec-websocket-protocol", "").split(",")
            if part.strip()
        }
        return any(secrets.compare_digest(part, api_token) for part in protocols)

    @app.middleware("http")
    async def require_sidecar_token(request: Request, call_next):
        # Preflights carry the requested header name, not its value. CORS checks the
        # Origin; the actual state-changing request still must authenticate.
        if (
            not api_token
            or request.method == "OPTIONS"
            or request.url.path in tokenless_paths
            # `/v1/board` carries its own, stronger auth: per-actor board tokens
            # (identity + access), designed to be handed to external harnesses and
            # other machines — which can never hold the machine-local sidecar token.
            or request.url.path.startswith("/v1/board/")
            or _request_authenticated(request)
        ):
            return await call_next(request)
        return JSONResponse(
            {"error": "missing or invalid smjworker sidecar token"},
            status_code=401,
        )

    app.add_middleware(
        CORSMiddleware,
        # Pinned to the desktop webview + localhost (see _ALLOWED_ORIGIN_RE): stops a random
        # website the user visits from reading local API responses cross-origin.
        allow_origin_regex=_ALLOWED_ORIGIN_RE.pattern,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # A GUI websocket whose client stopped reading is dropped, and every open websocket can be
    # aborted at shutdown, so neither holds the server up (ws_guard.py, OPE-251).
    from .ws_guard import WebsocketGuard

    app.add_middleware(WebsocketGuard)

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        # Starlette's ExceptionMiddleware sits INSIDE CORSMiddleware in the stack, so a
        # JSONResponse returned here still picks up CORS headers on the way out. Without
        # this handler, an uncaught exception (e.g. a bad numeric cast in stored prefs)
        # reaches the webview as an opaque "Failed to fetch" instead of a readable 500.
        logger.exception("unhandled exception on %s %s", request.method, request.url.path)
        return JSONResponse({"error": "internal error"}, status_code=500)

    app.state.manager = manager

    @app.get("/v1/health")
    def health(request: Request) -> dict[str, Any]:
        # `version` is the *sidecar's* build (coworker/_version.py). The desktop shell compares
        # it with its own version so a half-applied update (new GUI, old openworker-server.exe
        # — the 1.0.5→1.0.6 Windows incident) is reported instead of silently running stale.
        if api_token and not _request_authenticated(request):
            return {"status": "ok", "version": __version__}
        return {
            "status": "ok",
            "version": __version__,
            "default_workspace": manager.default_workspace,
            "model": manager.model,
        }

    @app.get("/v1/agents")
    def agents() -> dict[str, Any]:
        return {"agents": manager.list_agents()}

    @app.get("/v1/personas")
    def personas() -> dict[str, Any]:
        from ..personas.registry import include_unshipped

        # `internal` tells the GUI it may show internal-build affordances (the
        # "Not in this release" group, the Gallery entry point).
        return {"personas": manager.personas.list_all(), "internal": include_unshipped()}

    @app.get("/v1/inbox")
    def inbox(session_id: str = "", state: str = "") -> dict[str, Any]:
        from dataclasses import asdict

        # The cross-session Inbox list shows only Unattended (inbox-visibility) items; a per-session
        # query returns inline ones too, so the answer-in-context card sees parked attended prompts.
        items = manager.inbox.list(
            session_id=session_id or None,
            state=state or None,
            visibility=None if session_id else VIS_INBOX,
        )
        # Enrich with the originating session's context so the Inbox is self-contained — the
        # "go to session" chip needs title/agent/workspace without depending on a (possibly stale)
        # client-side session list, and can link straight to it.
        out: list[dict[str, Any]] = []
        for i in items:
            d = asdict(i)
            rec = manager.session_store.load(i.session_id)
            if (
                rec is None
                and not session_id
                and i.state == "pending"
                and i.session_id not in manager._engines
            ):
                # Lazy cleanup for legacy orphans (sessions deleted before delete_session
                # started closing their items): an orphaned prompt can never be answered.
                # A LIVE engine without a record yet (brand-new session, first turn still
                # running) is NOT an orphan — hence the engine guard.
                manager.cancel_weixin_watchdogs_for_session(i.session_id)
                manager.inbox.resolve_session(i.session_id)
                continue
            d["session_title"] = (rec.title if rec else None) or i.session_id
            d["session_agent"] = rec.agent if rec else None
            d["session_workspace"] = rec.workspace if rec else None
            d["session_exists"] = rec is not None
            out.append(d)
        return {"items": out}

    @app.post("/v1/inbox/{item_id}/resolve")
    async def resolve_inbox_item(item_id: str, body: dict) -> dict[str, Any]:
        # Idempotent + first-responder-wins: ok=False means it was already resolved elsewhere.
        # Routes through resolve_inbox so a restart-orphaned prompt durably resumes its turn.
        ok = await manager.resolve_inbox(item_id, str(body.get("resolution", "deny")))
        return {"ok": ok}

    @app.get("/v1/subscriptions")
    def subscriptions() -> dict[str, Any]:
        # Global view-only list: each (session → channel) subscription, enriched with the session's
        # title/agent and the channel its Inbox routes OUT to (so an inbound/outbound collision on
        # the same channel is visible).
        out: list[dict[str, Any]] = []
        for sub in manager.subscriptions.all():
            rec = manager.session_store.load(sub.session_id)
            agent = rec.agent if rec else ""
            routing = manager._routing_targets(sub.session_id, agent or "cowork")
            out.append(
                {
                    "session_id": sub.session_id,
                    "session_title": (rec.title if rec else None) or sub.session_id,
                    "agent": agent,
                    "channel": sub.channel,
                    # Display name from the channel buffer ("#ocw-test"), when any inbound
                    # message has carried one — the address stays the identifier.
                    "channel_name": manager.channel_buffer.name_for(sub.channel),
                    "routing_target": routing[0] if routing else None,
                    "collision": bool(routing and sub.channel in routing),
                }
            )
        return {"subscriptions": out}

    @app.get("/v1/channels/recent")
    def recent_channels() -> dict[str, Any]:
        # The picker's "recently-seen" source: channels the bot has received messages from,
        # plus weixin DM contacts (never buffered as a "channel" — see known_dm_contacts).
        channels = manager.channel_buffer.channels()
        seen = {c["channel"] for c in channels}
        for contact in manager.known_dm_contacts("weixin"):
            if contact["channel"] not in seen:
                channels.append(contact)
                seen.add(contact["channel"])
        return {"channels": channels}

    @app.get("/v1/unrouted")
    def unrouted() -> dict[str, Any]:
        # Dead-letter view: inbound messages with no destination + background-turn failures.
        return {"items": manager.unrouted.list()}

    @app.post("/v1/subscriptions")
    def subscribe(body: dict) -> dict[str, Any]:
        from ..subscriptions import resolve_channel

        session_id = str(body.get("session_id", "")).strip()
        raw = str(body.get("channel", ""))
        addr = resolve_channel(raw)
        if not session_id or not addr or ":" not in addr:
            if raw.strip().startswith("#"):
                # A bare #name can't be looked up locally — storing it literally would create a
                # subscription that never matches real traffic (resolve_channel returns "").
                return {
                    "ok": False,
                    "error": "Channel names can't be looked up — paste the channel ID "
                    "(channel name ▸ About) or the channel's Copy-link URL.",
                }
            return {"ok": False, "error": "need a session_id and a channel"}
        manager.subscriptions.subscribe(session_id, addr)
        return {"ok": True, "channel": addr}

    @app.post("/v1/subscriptions/remove")
    def unsubscribe(body: dict) -> dict[str, Any]:
        from ..subscriptions import resolve_channel

        session_id = str(body.get("session_id", "")).strip()
        addr = resolve_channel(str(body.get("channel", "")))
        removed = manager.subscriptions.unsubscribe(session_id, addr)
        return {"ok": True, "removed": removed}

    @app.get("/v1/inbox/reconcile")
    def reconcile_inbox(session_id: str) -> dict[str, Any]:
        # Called when a session resumes attended control (surface pending + recap inline).
        return manager.inbox.reconcile_on_resume(session_id)

    @app.get("/v1/inbox/routing")
    def inbox_routing() -> dict[str, Any]:
        return {"bindings": manager.inbox_routing.bindings()}

    @app.post("/v1/inbox/routing/binding")
    def set_inbox_binding(body: dict) -> dict[str, Any]:
        name = str(body.get("name", "")).strip()
        if not name:
            return {"ok": False, "error": "binding needs a `name`"}
        return manager.set_inbox_binding(
            name,
            channel=body.get("channel") or None,
            target=str(body.get("target", "")),
        )

    @app.get("/v1/sessions/{session_id}/unattended")
    def get_unattended(session_id: str) -> dict[str, Any]:
        return {"unattended": manager.unattended.is_unattended(session_id)}

    @app.get("/v1/sessions/{session_id}/reviewer-stats")
    def get_reviewer_stats(session_id: str) -> dict[str, Any]:
        # Auto-Approve metering (§1.7): checks/verdicts/tokens from the durable audit rows.
        # Drives the composer's "Auto-Approve · N checks" badge and the mode-menu summary.
        return manager.audit_store.reviewer_stats(session_id)

    @app.post("/v1/sessions/{session_id}/unattended")
    def set_unattended(session_id: str, body: dict) -> dict[str, Any]:
        # The GUI gates the on-transition behind a one-tap confirm; the manager records the
        # transition either way, so the change is answerable from the audit store.
        return manager.set_unattended(session_id, bool(body.get("unattended")))

    @app.get("/v1/sessions/{session_id}/skills")
    def session_skills(session_id: str, workspace: str = "") -> dict[str, Any]:
        # The rail's Skills group + the composer popup both read this (SKILLS-SPEC §4.1).
        return manager.session_skills_view(session_id, workspace or None)

    @app.post("/v1/sessions/{session_id}/skills")
    def set_session_skill(session_id: str, body: dict) -> dict[str, Any]:
        # A session mute. `clear` drops the override (inherit again); otherwise explicit
        # on/off. Nothing on disk changes — Settings owns permanent state.
        body = body or {}
        skill = str(body.get("skill", "")).strip()
        if not skill:
            return {"ok": False, "error": "skill required"}
        if body.get("clear"):
            manager.session_skills.clear(session_id, skill)
        else:
            manager.session_skills.set(
                session_id, skill, bool(body.get("enabled", False))
            )
        return manager.session_skills_view(
            session_id, str(body.get("workspace", "")) or None
        )

    @app.get("/v1/sessions/{session_id}/connections")
    def session_connections(session_id: str, persona: str = "") -> dict[str, Any]:
        # `persona` is the GUI's hint for brand-new sessions (no record yet) — without it the
        # view resolves to the default persona and shows the wrong defaults/recommends.
        # §6: the Sources drawer payload — connected connectors w/ state + recommended + ⚠ count.
        return manager.session_connections_view(session_id, persona or None)

    @app.post("/v1/sessions/{session_id}/connections")
    def set_session_connection(session_id: str, body: dict) -> dict[str, Any]:
        # §6: a session override. `clear` drops the override (inherit the persona default again);
        # otherwise set an explicit on/off. Return the refreshed view so the drawer can re-render.
        body = body or {}
        connector = str(body.get("connector", "")).strip()
        if not connector:
            return {"ok": False, "error": "connector required"}
        if body.get("clear"):
            manager.session_connections.clear(session_id, connector)
        else:
            manager.session_connections.set(
                session_id, connector, bool(body.get("enabled", False))
            )
        persona = str(body.get("persona", "")) or None
        return {
            "ok": True,
            "connections": manager.session_connections_view(session_id, persona),
        }

    @app.post("/v1/personas/install")
    def install_persona(body: dict) -> dict[str, Any]:
        # Returns a consent summary per persona; they land disabled pending the user's approval
        # (then POST /v1/personas/{id} {enabled:true, surfaced:true}).
        reg = manager.personas
        try:
            if body.get("git_url"):
                summaries = reg.install_from_git(str(body["git_url"]))
            elif body.get("dir"):
                summaries = reg.install_from_dir(str(body["dir"]))
            elif body.get("zip_b64"):
                # Sharing v1 (OPE-7): a bundle zip — the export format — round-trips
                # through the same dir installer + consent path.
                try:
                    data = base64.b64decode(str(body["zip_b64"]), validate=True)
                except (ValueError, binascii.Error):
                    return {"ok": False, "error": "Invalid archive encoding."}
                summaries = reg.install_from_zip(
                    data, str(body.get("filename", ""))
                )
            elif body.get("gallery_slug"):
                # Gallery install = fetch the manifest markdown from the cloud
                # (sign-in required), verify its hash, then reuse the exact
                # same parser + consent path as a local/Git install. The
                # gallery never changes the trust model: no executable code,
                # lands disabled pending consent.
                import hashlib
                import tempfile

                from .. import cloud
                from ..config import load_config

                slug = str(body["gallery_slug"]).strip()
                manifest = cloud.gallery_manifest(manager.secrets, load_config(), slug)
                if manifest is None:
                    return {
                        "ok": False,
                        "error": "gallery requires cloud sign-in (or the cloud is unreachable)",
                    }
                markdown = manifest.get("manifest_markdown", "")
                digest = "sha256:" + hashlib.sha256(markdown.encode()).hexdigest()
                if (
                    manifest.get("manifest_hash")
                    and manifest["manifest_hash"] != digest
                ):
                    return {"ok": False, "error": "manifest hash mismatch"}
                with tempfile.TemporaryDirectory() as td:
                    # Explicit UTF-8: install_from_dir reads this back as UTF-8, so a
                    # locale-codepage write (GBK on zh-CN Windows) would fail every
                    # gallery install whose manifest has non-ASCII content.
                    (Path(td) / f"{slug}.md").write_text(markdown, encoding="utf-8")
                    summaries = reg.install_from_dir(td)
                cloud.gallery_install_event(manager.secrets, load_config(), slug)
            else:
                return {
                    "ok": False,
                    "error": "provide a `dir`, `git_url`, `zip_b64`, or `gallery_slug`",
                }
        except Exception as e:  # surface manifest/clone errors to the caller
            return {"ok": False, "error": str(e)}
        return {"ok": True, "consent": summaries, "personas": reg.list_all()}

    @app.post("/v1/personas/{persona_id}/export")
    def export_persona(persona_id: str, body: dict) -> dict[str, Any]:
        # Sharing v1 (OPE-7): zip the persona's bundle into the chosen folder. The zip
        # is the import format — send it to a teammate, they import it from the picker.
        return manager.personas.export_persona(
            persona_id, str((body or {}).get("dir", ""))
        )

    @app.get("/v1/cloud/gallery/{slug}")
    def cloud_gallery_detail(slug: str) -> dict[str, Any]:
        """Solo page for one gallery coworker: publisher pitch + capabilities
        derived locally from the manifest (same parser as install)."""
        from .. import cloud
        from ..config import load_config

        body = cloud.gallery_detail(manager.secrets, load_config(), slug)
        if body is None:
            return {"ok": False, "error": "gallery requires cloud sign-in"}
        return body

    @app.get("/v1/cloud/gallery")
    def cloud_gallery() -> dict[str, Any]:
        """Gallery cards for the GUI. Signed out ⇒ ok:false (the gallery is a
        signed-in feature by design; local personas are unaffected)."""
        from .. import cloud
        from ..config import load_config

        body = cloud.gallery_list(manager.secrets, load_config())
        if body is None:
            return {
                "ok": False,
                "error": "gallery requires cloud sign-in",
                "personas": [],
            }
        return {"ok": True, "personas": body.get("personas", [])}

    @app.post("/v1/personas/{persona_id}")
    def update_persona(persona_id: str, body: dict) -> dict[str, Any]:
        reg = manager.personas
        archived = 0
        try:
            # The DEFAULT branch runs FIRST (audit 2026-09-13). The settings UI sends
            # whole rows, so an "unset the default and switch it off" click arrives as
            # one body: {"default": false, "enabled": false}. Handled the other way round
            # the disable is refused for being the default, and the user has to click
            # twice to express one intention.
            if body.get("default") is not None:
                if body["default"]:
                    reg.set_default(persona_id)
                elif persona_id == reg.default_id():
                    # default:false is "clear THE default", and the pointer's zero value
                    # is the baseline. Sent for a persona that is not the current default
                    # it is stale client state, never an instruction to move anyone
                    # else's default — no-op.
                    reg.clear_default()
            if "enabled" in body:
                # Disable archives the persona's sessions atomically (server-side, one
                # request) so any client gets the same semantic. See set_persona_enabled.
                archived = manager.set_persona_enabled(
                    persona_id, bool(body["enabled"])
                )["archived_sessions"]
            if "surfaced" in body:
                reg.set_surfaced(persona_id, bool(body["surfaced"]))
        except KeyError:
            return {
                "ok": False,
                "code": "unknown_persona",
                "error": f"unknown persona: {persona_id}",
            }
        except ValueError as e:
            # `code` is the stable name the GUI translates on; `error` stays the English
            # fallback for anything that does not know the code (audit 2026-09-13).
            return {
                "ok": False,
                "code": getattr(e, "code", ""),
                "error": str(e),
            }
        return {"ok": True, "personas": reg.list_all(), "archived_sessions": archived}

    @app.delete("/v1/personas/{persona_id}")
    def persona_delete(persona_id: str) -> dict[str, Any]:
        # Uninstall a non-builtin persona (snapshot dir + lifecycle state). Local
        # operation — works signed out, regardless of where the persona came from.
        try:
            manager.personas.uninstall(persona_id)
        except KeyError:
            return {"ok": False, "error": f"unknown persona: {persona_id}"}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "personas": manager.personas.list_all()}

    @app.get("/v1/personas/{persona_id}")
    def persona_detail(persona_id: str) -> dict[str, Any]:
        # §5 detail page: identity + capabilities + recommends(+connected) + default connections.
        detail = manager.persona_detail(persona_id)
        if detail is None:
            return {"ok": False, "error": f"unknown persona: {persona_id}"}
        return detail

    @app.get("/v1/personas/{persona_id}/media/{name}")
    def persona_media(persona_id: str, name: str) -> Any:
        # Screenshots from the persona bundle's media/ folder. The name is confined
        # to that folder: no separators, resolved path must stay inside it.
        from fastapi.responses import FileResponse, Response

        media_dir = manager.personas.media_dir(persona_id)
        if media_dir is None or "/" in name or "\\" in name or name.startswith("."):
            return Response(status_code=404)
        f = (media_dir / name).resolve()
        try:
            inside = f.is_relative_to(media_dir.resolve())
        except AttributeError:  # pragma: no cover — py<3.9 has no is_relative_to
            inside = str(f).startswith(str(media_dir.resolve()))
        if not inside or not f.is_file():
            return Response(status_code=404)
        return FileResponse(f)

    @app.post("/v1/personas/{persona_id}/enable")
    def persona_enable(persona_id: str, body: dict) -> dict[str, Any]:
        # Dedicated §5/§8 route; delegates to the same manager toggle as POST /v1/personas/{id}
        # (so disable archives the persona's sessions here too).
        try:
            manager.set_persona_enabled(
                persona_id, bool((body or {}).get("enabled", True))
            )
        except KeyError:
            return {
                "ok": False,
                "code": "unknown_persona",
                "error": f"unknown persona: {persona_id}",
            }
        except ValueError as e:
            return {"ok": False, "code": getattr(e, "code", ""), "error": str(e)}
        return {"ok": True, "personas": manager.personas.list_all()}

    @app.post("/v1/personas/{persona_id}/connections")
    def persona_set_connection(persona_id: str, body: dict) -> dict[str, Any]:
        # §5: flip a persona-default connector on/off; re-reads so the client can refresh.
        body = body or {}
        connector = str(body.get("connector", "")).strip()
        if not connector:
            return {"ok": False, "error": "connector required"}
        return manager.set_persona_connection(
            persona_id, connector, bool(body.get("enabled", False))
        )

    @app.get("/v1/skills")
    def skills(workspace: str = "") -> dict[str, Any]:
        return {"skills": manager.list_skills(workspace or None)}

    @app.post("/v1/skills")
    def create_skill(body: dict) -> dict[str, Any]:
        return manager.create_skill(body or {})

    # External skill sources + updates (来源与升级 §1, §6–§7). Registered before the
    # /v1/skills/{name} routes so the literal paths are matched first.
    @app.get("/v1/skills/sources")
    def skill_sources() -> dict[str, Any]:
        return manager.list_skill_sources()

    @app.post("/v1/skills/sources")
    def add_skill_source(body: dict) -> dict[str, Any]:
        return manager.add_skill_source(body or {})

    @app.patch("/v1/skills/sources/{source_id}")
    def set_skill_source(source_id: str, body: dict) -> dict[str, Any]:
        return manager.set_skill_source(source_id, body or {})

    @app.delete("/v1/skills/sources/{source_id}")
    def remove_skill_source(source_id: str) -> dict[str, Any]:
        return manager.remove_skill_source(source_id)

    @app.get("/v1/skills/updates")
    def skill_updates(workspace: str = "") -> dict[str, Any]:
        return manager.skill_updates(workspace or None)

    @app.post("/v1/skills/updates/check")
    def check_skill_updates(body: Optional[dict] = None) -> dict[str, Any]:
        return manager.check_skill_updates(str((body or {}).get("workspace", "")) or None)

    @app.post("/v1/skills/updates/apply")
    def apply_skill_updates(body: dict) -> dict[str, Any]:
        return manager.apply_skill_updates(body or {})

    @app.get("/v1/skills/github-token")
    def get_skills_github_token() -> dict[str, Any]:
        return manager.get_skills_github_token_status()

    @app.put("/v1/skills/github-token")
    def set_skills_github_token(body: dict) -> dict[str, Any]:
        return manager.set_skills_github_token(str((body or {}).get("token", "")))

    @app.delete("/v1/skills/github-token")
    def clear_skills_github_token() -> dict[str, Any]:
        return manager.clear_skills_github_token()

    @app.post("/v1/skills/{name}/rollback")
    def rollback_skill(name: str, body: Optional[dict] = None) -> dict[str, Any]:
        return manager.rollback_skill(name, body or {})

    @app.patch("/v1/skills/{name}")
    def update_skill(name: str, body: dict) -> dict[str, Any]:
        return manager.update_skill(name, body or {})

    @app.delete("/v1/skills/{name}")
    def delete_skill(name: str, workspace: str = "") -> dict[str, Any]:
        return manager.delete_skill(name, workspace or None)

    @app.post("/v1/skills/{name}/move")
    def move_skill(name: str, body: dict) -> dict[str, Any]:
        return manager.move_skill(name, body or {})

    @app.post("/v1/skills/{name}/reveal")
    def reveal_skill(name: str, body: dict) -> dict[str, Any]:
        # §6 "Show folder": open the skill's folder in the OS file manager (local machine).
        return manager.reveal_skill(name, str((body or {}).get("workspace", "")) or None)

    @app.post("/v1/skills/upload")
    def stage_skill_upload(body: dict) -> dict[str, Any]:
        # Stage → preview; nothing is installed until /upload/confirm (SKILLS-SPEC §4.2).
        data_b64 = str((body or {}).get("data_b64", ""))
        if not data_b64:
            return {"ok": False, "error": "No archive supplied."}
        try:
            data = base64.b64decode(data_b64, validate=True)
        except (ValueError, binascii.Error):
            return {"ok": False, "error": "Invalid archive encoding."}
        return manager.stage_skill_upload(data, str((body or {}).get("filename", "")))

    @app.post("/v1/skills/import-folder")
    def import_skill_folder(body: dict) -> dict[str, Any]:
        # Desktop path: the GUI picks a folder and passes its local path. Same staging →
        # preview → confirm as an upload; only the source differs. Local server, same
        # trust level as the folder-grant routes.
        path = str((body or {}).get("path", "")).strip()
        if not path:
            return {"ok": False, "error": "No folder supplied."}
        return manager.stage_skill_folder(path)

    @app.post("/v1/skills/upload/confirm")
    def confirm_skill_upload(body: dict) -> dict[str, Any]:
        return manager.confirm_skill_upload(body or {})

    register_library_routes(app, manager)  # /v1/library* — pack browsing + install (P0+P2)

    @app.get("/v1/workspaces/recent")
    def recent_workspaces() -> dict[str, Any]:
        return {"workspaces": manager.recent_workspaces()}

    @app.get("/v1/projects")
    def list_projects(include_archived: bool = True) -> dict[str, Any]:
        return {
            "projects": manager.list_projects(include_archived=include_archived),
            "default_parent_dir": str(manager.projects_base()),
        }

    @app.post("/v1/projects")
    def create_project(body: dict) -> dict[str, Any]:
        return manager.create_project(body or {})

    @app.patch("/v1/projects/{project_id}")
    def update_project(project_id: str, body: dict) -> dict[str, Any]:
        return manager.update_project(project_id, body or {})

    @app.delete("/v1/projects/{project_id}")
    def delete_project(project_id: str, delete_sessions: bool = False) -> dict[str, Any]:
        return manager.delete_project(project_id, delete_sessions=delete_sessions)

    @app.post("/v1/projects/{project_id}/reveal")
    def reveal_project(project_id: str) -> dict[str, Any]:
        return manager.reveal_project(project_id)

    @app.post("/v1/workspaces/open")
    def open_workspace(body: dict) -> dict[str, Any]:
        return manager.open_workspace(
            body.get("path", ""), create=bool(body.get("create"))
        )

    @app.get("/v1/workspaces/trusted")
    def trusted_workspaces() -> dict[str, Any]:
        return {"workspaces": manager.trusted_workspaces()}

    @app.post("/v1/workspaces/trust")
    def set_workspace_trust(body: dict) -> dict[str, Any]:
        return manager.set_workspace_trust(
            str((body or {}).get("path", "")),
            trusted=bool((body or {}).get("trusted", False)),
        )

    @app.post("/v1/workspaces/temp")
    def provision_temp_workspace(body: dict) -> dict[str, Any]:
        # UX-029: a code-family session starting "in a temporary folder" — created only
        # at send time, with git ready. Knowledge families keep their auto-provisioned dir.
        return manager.provision_temp_workspace(
            str((body or {}).get("session_id", "")),
            git=bool((body or {}).get("git", True)),
        )

    @app.post("/v1/sessions/{session_id}/save-as-project")
    def save_session_as_project(session_id: str, body: dict) -> dict[str, Any]:
        # UX-029 "Save as project…": move the temporary folder somewhere real and bind project.
        body = body or {}
        return manager.save_temp_as_project(
            session_id,
            str(body.get("path", "")),
            name=body.get("name"),
            mode=str(body.get("mode") or ("auto" if body.get("name") and not body.get("path") else "existing")),
            parent_dir=body.get("parent_dir"),
        )

    @app.post("/v1/workspaces/pick")
    async def pick_workspace() -> dict[str, Any]:
        # Native folder picker opened by the LOCAL sidecar (browser GUIs can't get absolute
        # paths from web file dialogs). Off the event loop: blocks until pick/cancel.
        return await asyncio.to_thread(manager.pick_native_folder)

    @app.get("/v1/sessions")
    def sessions(workspace: str | None = None) -> dict[str, Any]:
        return {"sessions": manager.list_sessions(workspace)}

    @app.get("/v1/sessions/{session_id}/messages")
    def session_messages(session_id: str) -> dict[str, Any]:
        return {"messages": manager.session_messages(session_id)}

    # Observability (§12): the recorded turns and steps of a session.
    @app.get("/v1/sessions/{session_id}/turns")
    def session_turns(session_id: str) -> dict[str, Any]:
        return manager.recording_turns(session_id)

    @app.get("/v1/sessions/{session_id}/turns/{turn_id}/steps")
    def session_turn_steps(session_id: str, turn_id: str) -> dict[str, Any]:
        return manager.recording_turn_steps(session_id, turn_id)

    @app.get("/v1/sessions/{session_id}/steps/{step_id}")
    def session_step(session_id: str, step_id: str) -> dict[str, Any]:
        return manager.recording_step(session_id, step_id)

    @app.get("/v1/sessions/{session_id}/usage")
    def session_recorded_usage(session_id: str) -> dict[str, Any]:
        return manager.recording_usage(session_id)

    # OB-3: a turn's Issues, and "I have looked" (clears the session's amber dot).
    @app.get("/v1/sessions/{session_id}/turns/{turn_id}/issues")
    def session_turn_issues(session_id: str, turn_id: str) -> dict[str, Any]:
        return manager.recording_turn_issues(session_id, turn_id)

    @app.post("/v1/sessions/{session_id}/issues/seen")
    def session_issues_seen(session_id: str) -> dict[str, Any]:
        return manager.mark_recording_issues_seen(session_id)

    # OB-6: Settings > Observability. Keys are write-only: answers carry masked hints, never a
    # value. Off by default (then there is no exporter, no thread and no connection).
    @app.get("/v1/observability/settings")
    def observability_settings() -> dict[str, Any]:
        return manager.observability.get_settings()

    @app.put("/v1/observability/settings")
    def observability_settings_put(body: dict):
        code, answer = manager.observability.put_settings(body or {})
        return JSONResponse(answer, status_code=code)

    @app.post("/v1/observability/test")
    async def observability_test() -> dict[str, Any]:
        return await asyncio.to_thread(manager.observability.send_test)

    @app.get("/v1/observability/status")
    def observability_status(day_start_ms: Optional[int] = None) -> dict[str, Any]:
        # "Today" is the viewer's day: the desktop sends when it began (Phase 3 TD3-2).
        return manager.observability.status(day_start_ms=day_start_ms)

    # Phase 3 (design §4): rollups over many turns. Days are the viewer's: the desktop sends
    # its own local day boundaries as epoch ms (TD3-2). Tokens only, never prices.
    def _period(from_: Optional[int], to: Optional[int], days: Optional[str]) -> tuple[int, int, list]:
        from ..observability.rollups import parse_days

        parsed = parse_days(days) if days else []
        start = int(from_) if from_ is not None else (parsed[0][1] if parsed else 0)
        end = int(to) if to is not None else (parsed[-1][2] if parsed else int(time.time() * 1000) + 1)
        if end <= start:
            raise ValueError("`to` must be after `from`")
        return start, end, parsed

    @app.get("/v1/observability/rollup")
    def observability_rollup(request: Request, to: Optional[int] = None, days: Optional[str] = None,
                             group: str = "all", persona_id: Optional[str] = None,
                             task_id: Optional[str] = None):
        try:
            start, end, parsed = _period(request.query_params.get("from"), to, days)
            groups = [g for g in group.split(",") if g] or ["all"]
            if "day" in groups and not parsed:
                raise ValueError("grouping by day needs `days`")
            where = {k: v for k, v in (("persona_id", persona_id), ("task_id", task_id)) if v}
            return manager.usage_rollup(start=start, end=end, group=groups, days=parsed, where=where)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/v1/observability/turns")
    def observability_heaviest(request: Request, to: Optional[int] = None, order: str = "tokens", limit: int = 20,
                               persona_id: Optional[str] = None):
        if order != "tokens":
            return JSONResponse({"error": "order must be tokens"}, status_code=400)
        try:
            start, end, _ = _period(request.query_params.get("from"), to, None)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return manager.usage_heaviest(start=start, end=end, limit=limit, persona_id=persona_id)

    @app.get("/v1/observability/approver")
    def observability_approver(request: Request, to: Optional[int] = None, persona_id: Optional[str] = None):
        try:
            start, end, _ = _period(request.query_params.get("from"), to, None)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return manager.usage_approver(start=start, end=end, persona_id=persona_id)

    @app.get("/v1/observability/ratings")
    def observability_ratings(request: Request, to: Optional[int] = None, persona_id: Optional[str] = None):
        # T3-10: the Ratings card on Usage
        try:
            start, end, _ = _period(request.query_params.get("from"), to, None)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return manager.usage_ratings(start=start, end=end, persona_id=persona_id)

    @app.get("/v1/personas/{persona_id}/doing")
    def persona_doing(persona_id: str, days: int = 30, to: Optional[int] = None) -> dict[str, Any]:
        return manager.persona_doing(persona_id, days=days, end=to)

    @app.get("/v1/personas/{persona_id}/versions/diff")
    def persona_version_diff(request: Request, persona_id: str, to: str = ""):
        result = manager.persona_version_diff(persona_id, request.query_params.get("from") or "", to)
        return JSONResponse(result, status_code=404 if "error" in result else 200)

    # OB-5: the footer numbers under each answer, and the turn's rating.
    @app.get("/v1/sessions/{session_id}/footers")
    def session_footers(session_id: str) -> dict[str, Any]:
        return manager.session_footers(session_id)

    @app.get("/v1/sessions/{session_id}/turns/{turn_id}/feedback")
    def turn_feedback(session_id: str, turn_id: str) -> dict[str, Any]:
        return manager.turn_feedback(session_id, turn_id)

    @app.put("/v1/sessions/{session_id}/turns/{turn_id}/feedback")
    def turn_feedback_put(session_id: str, turn_id: str, body: dict):
        code, answer = manager.put_turn_feedback(session_id, turn_id, body or {})
        return JSONResponse(answer, status_code=code)

    @app.patch("/v1/sessions/{session_id}")
    def session_patch(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        if "project_id" in body:
            return manager.move_session_to_project(session_id, body.get("project_id"))
        if "pinned" in body or "archived" in body:
            return manager.set_session_flags(
                session_id,
                pinned=bool(body["pinned"]) if "pinned" in body else None,
                archived=bool(body["archived"]) if "archived" in body else None,
            )
        return manager.rename_session(session_id, str(body.get("title", "")))

    @app.delete("/v1/sessions/{session_id}")
    def session_delete(session_id: str) -> dict[str, Any]:
        return manager.delete_session(session_id)

    @app.get("/v1/sessions/{session_id}/tasks")
    def get_session_tasks(session_id: str) -> dict[str, Any]:
        # Background subagents: the Subagents section's registry view. A live engine
        # answers from its registry; otherwise the supplemental record answers, so
        # history shows before the session's first turn after a restart.
        engine = manager._engines.get(session_id)
        reg = getattr(engine, "agent_tasks", None) if engine else None
        if reg is not None:
            return {"agents": reg.snapshot()}
        rows = manager.agent_task_store.load(session_id)
        rows.sort(key=lambda r: r.get("created") or 0, reverse=True)
        return {"agents": [{k: v for k, v in r.items() if k != "report"} for r in rows]}

    @app.get("/v1/sessions/{session_id}/tasks/{task_id}/transcript")
    def get_session_task_transcript(session_id: str, task_id: str) -> dict[str, Any]:
        # A child's full message log, on demand only — for an audit or a future read-only
        # viewer. Never streamed.
        messages = manager.agent_task_store.read_transcript(session_id, task_id)
        if messages is None:
            raise HTTPException(status_code=404, detail="no transcript for that subagent run")
        return {"task_id": task_id, "messages": messages}

    @app.get("/v1/sessions/{session_id}/roots")
    def session_roots(session_id: str) -> dict[str, Any]:
        return {"roots": manager.get_roots(session_id)}

    @app.post("/v1/sessions/{session_id}/roots")
    def session_add_root(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.add_root(
            session_id, str(body.get("path", "")), bool(body.get("writable", False))
        )

    @app.delete("/v1/sessions/{session_id}/roots")
    def session_remove_root(session_id: str, path: str) -> dict[str, Any]:
        return manager.remove_root(session_id, path)

    @app.get("/v1/sessions/{session_id}/artifacts")
    def session_artifacts(session_id: str) -> dict[str, Any]:
        return {"artifacts": manager.list_artifacts(session_id)}

    @app.get("/v1/sessions/{session_id}/artifacts/read")
    def session_artifact_read(session_id: str, path: str) -> dict[str, Any]:
        return manager.read_artifact(session_id, path)

    @app.post("/v1/sessions/{session_id}/artifacts/reveal")
    def session_artifact_reveal(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.reveal_artifact(
            session_id, str(body.get("path", "")), str(body.get("mode", "reveal"))
        )

    # Agent teams (OPE-96): the session's board (workspace-keyed space) + journal
    # overview. Mutations act as the USER — the human side of the gates.
    @app.get("/v1/sessions/{session_id}/board")
    def session_board(session_id: str) -> dict[str, Any]:
        return manager.session_board(session_id)

    @app.get("/v1/sessions/{session_id}/board/item")
    def session_board_item(session_id: str, id: int) -> dict[str, Any]:
        return manager.board_item_detail(session_id, int(id))

    @app.get("/v1/sessions/{session_id}/board/attachment")
    def session_board_attachment(session_id: str, name: str):
        from fastapi.responses import Response

        try:
            data, mime = manager.board_attachment(session_id, name)
        except TeamsBoardError as error:
            return JSONResponse({"error": str(error)}, status_code=404)
        return Response(
            content=data,
            media_type=mime,
        )

    @app.post("/v1/sessions/{session_id}/board/comment")
    def session_board_comment(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.board_comment(
            session_id, int(body.get("item", 0)), str(body.get("body", ""))
        )

    @app.post("/v1/sessions/{session_id}/board/transition")
    def session_board_transition(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.board_transition(
            session_id,
            int(body.get("item", 0)),
            str(body.get("to", "")),
            comment=str(body.get("comment", "")),
        )

    @app.get("/v1/teams/{team_id}/chat")
    def team_chat(team_id: str) -> dict[str, Any]:
        return manager.team_chat(team_id)

    @app.post("/v1/teams/{team_id}/chat")
    def team_chat_post(team_id: str, body: dict) -> dict[str, Any]:
        return manager.post_team_chat(team_id, str((body or {}).get("text", "")))

    @app.get("/v1/teams/journal")
    def teams_journal() -> dict[str, Any]:
        return {"cases": manager.journal_overview()}

    # ---- The open board surface (OPE-100): token-authenticated `/v1/board` API.
    # Identity is the TOKEN (actor+role bound at mint, resolved per request, never
    # client-asserted); authority is the STORE — the same double gate in-app agents
    # get. This is the one wire protocol every external front door rides:
    # RemoteDialect (the `ocw` CLI, the team-board MCP server, headless instances)
    # today, a hosted board service later. Tokens are required even on loopback —
    # they carry identity, not just access.

    def _board_actor(request: Request):
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        return manager.board_tokens.resolve(token)

    def _board(request: Request, handler):
        actor = _board_actor(request)
        if actor is None:
            return JSONResponse(
                {"error": "board token required (Authorization: Bearer …) — mint"
                          " one with `ocw board token` on the serving machine"},
                status_code=401,
            )
        try:
            return handler(actor)
        except TeamsBoardNotFoundError as error:
            return JSONResponse({"error": str(error)}, status_code=404)
        except TeamsAuthorityError as error:
            return JSONResponse({"error": str(error)}, status_code=403)
        except (TeamsBoardError, ValueError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)

    @app.get("/v1/board/whoami")
    def board_whoami(request: Request):
        return _board(
            request, lambda actor: {"actor": actor.id, "role": actor.role.value}
        )

    @app.get("/v1/board/spaces")
    def board_spaces(request: Request):
        return _board(request, lambda actor: {"spaces": manager.team_store.spaces()})

    @app.get("/v1/board/items")
    def board_list_items(
        request: Request, space: str, state: str = "", assignee: str = ""
    ):
        return _board(
            request,
            lambda actor: {
                "items": manager.team_store.list_items(
                    space, actor, state=state or None, assignee=assignee or None
                )
            },
        )

    @app.get("/v1/board/item")
    def board_get_item(request: Request, space: str, id: int):
        return _board(
            request,
            lambda actor: manager.team_store.get_item(space, int(id), actor=actor),
        )

    @app.post("/v1/board/items")
    def board_create_item(request: Request, body: dict):
        body = body or {}

        def run(actor):
            item = manager.team_store.create_item(
                str(body.get("space", "")),
                actor,
                title=str(body.get("title", "")),
                criteria=str(body.get("criteria", "")),
                description=str(body.get("description", "")),
                parent=(
                    int(body["parent"]) if body.get("parent") is not None else None
                ),
                case=str(body.get("case") or "") or None,
            )
            manager.kick_team_tick()  # a new filing is lead-subscription news
            return item

        return _board(request, run)

    @app.post("/v1/board/items/transition")
    def board_transition_item(request: Request, body: dict):
        body = body or {}

        def run(actor):
            item = manager.team_store.transition(
                str(body.get("space", "")),
                actor,
                int(body.get("id", 0)),
                str(body.get("to", "")),
                comment=str(body.get("comment", "")),
                refs=[str(ref) for ref in body.get("refs") or []],
            )
            manager.kick_team_tick()  # review/blocked should reach the lead now
            return item

        return _board(request, run)

    @app.post("/v1/board/items/comment")
    def board_comment_item(request: Request, body: dict):
        body = body or {}
        return _board(
            request,
            lambda actor: manager.team_store.comment(
                str(body.get("space", "")),
                actor,
                int(body.get("id", 0)),
                str(body.get("body", "")),
                refs=[str(ref) for ref in body.get("refs") or []],
            ),
        )

    @app.post("/v1/board/items/assign")
    def board_assign_item(request: Request, body: dict):
        body = body or {}

        def run(actor):
            item = manager.team_store.assign(
                str(body.get("space", "")),
                actor,
                int(body.get("id", 0)),
                str(body.get("assignee", "")),
            )
            manager.kick_team_tick()  # the assignee's queue has news
            return item

        return _board(request, run)

    @app.post("/v1/board/items/claim")
    def board_claim_item(request: Request, body: dict):
        body = body or {}

        def run(actor):
            item = manager.team_store.claim(
                str(body.get("space", "")), actor, int(body.get("id", 0))
            )
            manager.kick_team_tick()  # claims land in the lead's feed
            return item

        return _board(request, run)

    @app.post("/v1/board/link")
    def board_link_items(request: Request, body: dict):
        body = body or {}
        return _board(
            request,
            lambda actor: manager.team_store.link(
                str(body.get("space", "")),
                actor,
                int(body.get("src", 0)),
                str(body.get("kind", "")),
                int(body.get("dst", 0)),
            ),
        )

    @app.post("/v1/board/items/attach")
    def board_attach(request: Request, body: dict):
        body = body or {}

        def run(actor):
            manager.team_store.require_attachment_write(
                str(body.get("space", "")), actor, int(body.get("id", 0))
            )
            raw = str(body.get("data_b64", ""))
            # Cheap pre-decode bound: base64 is ~4/3 of the payload, so anything
            # multiples over the cap is refused before allocating the decode.
            if len(raw) > 15 * 1024 * 1024:
                return JSONResponse(
                    {"error": "attachment exceeds 10MB"}, status_code=400
                )
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                return JSONResponse(
                    {"error": "data_b64 is not valid base64"}, status_code=400
                )
            ref = manager.attachment_store.put(
                data, str(body.get("filename", ""))
            )
            filename = str(body.get("filename", ""))
            event = manager.team_store.attach_ref(
                str(body.get("space", "")),
                actor,
                int(body.get("id", 0)),
                str(body.get("caption", "")) or f"attached {filename}",
                ref,
            )
            return {"ref": ref, "seq": event["seq"]}

        return _board(request, run)

    @app.get("/v1/board/attachment")
    def board_attachment(request: Request, name: str, space: str):
        def run(actor):
            from fastapi.responses import Response

            manager.team_store.require_attachment_access(space, actor, name)
            path = manager.attachment_store.path_for(name)
            return Response(
                content=path.read_bytes(),
                media_type=manager.attachment_store.mime_for(name),
            )

        return _board(request, run)

    @app.get("/v1/board/policy")
    def board_get_policy(request: Request, space: str):
        return _board(request, lambda actor: manager.team_store.policy(space))

    @app.post("/v1/board/policy")
    def board_set_policy(request: Request, body: dict):
        body = body or {}
        return _board(
            request,
            lambda actor: manager.team_store.set_policy(
                str(body.get("space", "")), actor, claims=str(body.get("claims", ""))
            ),
        )

    @app.get("/v1/board/pending")
    def board_pending(request: Request, space: str, limit: int = 200):
        # The actor's FEED: events on its slice since its cursor — interest
        # follows the assignment relation, same projection in-app workers use.
        return _board(
            request,
            lambda actor: {
                "events": manager.team_store.feed_for(
                    space, actor.id, limit=int(limit)
                )
            },
        )

    @app.post("/v1/board/consume")
    def board_consume(request: Request, body: dict):
        body = body or {}

        def run(actor):
            manager.team_store.consume_feed(
                str(body.get("space", "")), actor.id, int(body.get("upto_seq", 0))
            )
            return {"ok": True}

        return _board(request, run)

    @app.get("/v1/board/journal/cases")
    def board_journal_cases(request: Request):
        return _board(
            request, lambda actor: {"cases": manager.journal_store.overview(actor)}
        )

    @app.get("/v1/board/journal")
    def board_journal_read(
        request: Request,
        case: str,
        item: Optional[int] = None,
        author: str = "",
        kind: str = "",
        entity: str = "",
        include_raw: str = "",
        limit: int = 100,
    ):
        return _board(
            request,
            lambda actor: {
                "entries": manager.journal_store.read(
                    actor,
                    case,
                    item=item,
                    author=author or None,
                    kind=kind or None,
                    entity=entity or None,
                    include_raw=bool(include_raw),
                    limit=int(limit),
                )
            },
        )

    @app.post("/v1/board/journal")
    def board_journal_append(request: Request, body: dict):
        body = body or {}
        return _board(
            request,
            lambda actor: manager.journal_store.append(
                actor,
                str(body.get("case", "")),
                str(body.get("body", "")),
                kind=str(body.get("kind") or "note"),
                space=str(body.get("space") or "") or None,
                item=int(body["item"]) if body.get("item") is not None else None,
                entities=[str(e) for e in body.get("entities") or []],
                refs=[str(ref) for ref in body.get("refs") or []],
            ),
        )

    @app.get("/v1/memory")
    def memory() -> dict[str, Any]:
        return {"memory": manager.list_memory()}

    @app.post("/v1/memory")
    def add_memory(body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.add_memory(
            str(body.get("content", "")), str(body.get("scope", "workspace"))
        )

    # Declared before the /{item_id} routes so "settings" can never be parsed as an id.
    @app.get("/v1/memory/settings")
    def memory_settings() -> dict[str, Any]:
        return manager.get_memory_settings()

    @app.put("/v1/memory/settings")
    def memory_settings_put(body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.set_memory_settings(
            enabled=bool(body["enabled"]) if "enabled" in body else None,
            user_rules=str(body["user_rules"]) if "user_rules" in body else None,
        )

    @app.patch("/v1/memory/{item_id}")
    def memory_patch(item_id: int, body: dict) -> dict[str, Any]:
        return manager.update_memory(item_id, str((body or {}).get("content", "")))

    @app.delete("/v1/memory/{item_id}")
    def memory_delete(item_id: int) -> dict[str, Any]:
        return manager.delete_memory(item_id)

    @app.delete("/v1/memory")
    def memory_delete_all() -> dict[str, Any]:
        return manager.delete_all_memory()

    # -- project bindings (pass 20 / UX-044) --------------------------------------

    @app.get("/v1/sessions/{session_id}/project-menu")
    def project_menu(session_id: str, kind: str = "memory") -> dict[str, Any]:
        return manager.project_menu(session_id, kind)

    @app.put("/v1/sessions/{session_id}/bindings")
    def put_binding(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        name = body.get("name")
        return manager.set_binding(
            session_id, str(body.get("kind", "")), str(name) if name else None
        )

    @app.post("/v1/sessions/{session_id}/project-name")
    def name_project(session_id: str, body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.name_current_project(
            session_id, str(body.get("kind", "")), str(body.get("name", ""))
        )

    @app.post("/v1/chat/completions")
    def chat_completions(body: dict) -> dict[str, Any]:
        model = body.get("model", manager.model)
        turn = manager.provider_complete(
            model, body.get("messages", []), body.get("tools")
        )
        return _openai_response(model, turn)

    @app.post("/v1/prompt/enhance")
    def enhance_prompt(body: dict) -> dict[str, Any]:
        body = body or {}
        return manager.enhance_prompt(body.get("text", ""), body.get("model"))

    # -- MCP servers ------------------------------------------------------------
    @app.get("/v1/mcp")
    def mcp_list() -> dict[str, Any]:
        return {"servers": manager.list_mcp()}

    @app.post("/v1/mcp")
    def mcp_add(body: dict) -> dict[str, Any]:
        name = body.get("name")
        config = body.get("config")
        if not name or not isinstance(config, dict):
            return {"ok": False, "error": "name and config required"}
        return manager.add_mcp(name, config)

    @app.patch("/v1/mcp/{name}")
    def mcp_patch(name: str, body: dict) -> dict[str, Any]:
        return manager.patch_mcp(name, body or {})

    @app.delete("/v1/mcp/{name}")
    def mcp_delete(name: str) -> dict[str, Any]:
        return manager.delete_mcp(name)

    @app.get("/v1/mcp/{name}/tools")
    async def mcp_tools(name: str) -> dict[str, Any]:
        return await manager.mcp_tools(name)

    @app.post("/v1/mcp/{name}/connect")
    async def mcp_connect(name: str) -> dict[str, Any]:
        # Connect now. For `auth: oauth` servers the first connect opens the system
        # browser and waits on the loopback callback — that can take minutes, so it
        # runs as a background task; the GUI polls /v1/mcp for the status flip
        # (authorizing → connected | needs_auth + last_error).
        manager.begin_mcp_connect(name)  # authorizing shows on the very next poll
        manager.spawn_background(manager.connect_mcp(name))
        return {"ok": True, "started": True}

    @app.post("/v1/mcp/{name}/signout")
    async def mcp_signout(name: str) -> dict[str, Any]:
        return await manager.signout_mcp(name)

    @app.get("/mcp/oauth/callback")
    async def mcp_oauth_callback(
        code: str = "", state: str = "", error: str = ""
    ) -> Any:
        # Loopback landing for the MCP OAuth browser flow (mcp/oauth.py). Browser-facing:
        # returns the same styled page as the managed-connector callbacks.
        from fastapi.responses import HTMLResponse

        from ..mcp import oauth as mcp_oauth

        if error:
            return HTMLResponse(
                _browser_page(
                    "Sign-in failed",
                    "The service reported an error. Return to smjworker and try again.",
                    ok=False,
                    error=error,
                ),
                status_code=400,
            )
        if not code or not mcp_oauth.deliver_callback(code, state or None):
            return HTMLResponse(
                _browser_page(
                    "Nothing waiting for this sign-in",
                    "The sign-in may have timed out. Return to smjworker and start it again.",
                    ok=False,
                ),
                status_code=400,
            )
        return HTMLResponse(
            _browser_page(
                "Connected",
                "Sign-in complete. You can close this tab and return to smjworker.",
                ok=True,
            )
        )

    @app.post("/v1/mcp/reload")
    async def mcp_reload() -> dict[str, Any]:
        return await manager.reload_mcp()

    # -- connectors (Slack / Telegram / …) --------------------------------------
    @app.get("/v1/connectors")
    def connectors_list() -> dict[str, Any]:
        return {"connectors": manager.list_connectors()}

    async def _refresh_listeners_if_two_way(name: str) -> None:
        # New/removed creds only take effect when the platform socket reconnects (Socket Mode
        # authenticates at connect time) — hot-reload the listeners in-process so pasting
        # tokens works immediately, no sidecar restart (§19).
        from ..connectors.config import PLATFORMS

        if name in PLATFORMS:
            try:
                await manager.refresh_gateway()
            except Exception:
                pass  # a listener that fails to come up must not fail the save

    @app.post("/v1/connectors/{name}/connect")
    async def connector_connect(name: str, body: dict) -> dict[str, Any]:
        fields = body.get("fields") if isinstance(body, dict) else None
        # experimental connectors require the caller to explicitly acknowledge the risk notice
        acknowledged = bool(isinstance(body, dict) and body.get("acknowledge_risk"))
        # token validation does a blocking HTTP call → keep it off the event loop
        result = await asyncio.to_thread(
            lambda: manager.connect_connector(
                name, fields or {}, acknowledged=acknowledged
            )
        )
        if result.get("ok"):
            await _refresh_listeners_if_two_way(name)
        return result

    @app.post("/v1/connectors/{name}/mcp-connect")
    async def connector_mcp_connect(name: str) -> dict[str, Any]:
        # One-click connect for an MCP-backed connector: the browser OAuth flow can
        # take minutes, so it runs in the background; the GUI polls /v1/connectors
        # until the card flips to connected (mode "mcp").
        from ..connectors.descriptors import get_descriptor

        d = get_descriptor(name)
        if d is None or not d.mcp_url:
            return {"ok": False, "error": f"{name} has no MCP connect path"}
        manager.spawn_background(manager.mcp_connect_connector(name))
        return {"ok": True, "started": True}

    @app.post("/v1/connectors/weixin/qr-login")
    async def weixin_qr_login() -> dict[str, Any]:
        # QR login for personal WeChat: scanning + phone confirm can take minutes,
        # so the flow runs as a background task; the GUI polls qr-status until the
        # state flips to "confirmed" (profile written, gateway reloaded) or "failed".
        return await manager.weixin_qr_start()

    @app.get("/v1/connectors/weixin/qr-status")
    async def weixin_qr_status() -> dict[str, Any]:
        return manager.weixin_qr_status()

    @app.post("/v1/connectors/{name}/disconnect")
    async def connector_disconnect(name: str) -> dict[str, Any]:
        # Managed profiles: best-effort flip of the cloud metadata record first
        # (network call → off the loop). Local deletion always proceeds.
        from .. import cloud
        from ..config import load_config

        await asyncio.to_thread(
            lambda: cloud.cloud_disconnect(manager.secrets, load_config(), name)
        )
        result = manager.disconnect_connector(name)
        await _refresh_listeners_if_two_way(name)
        return result

    @app.post("/v1/connectors/slack/workspaces/{team_id}/disconnect")
    async def slack_workspace_disconnect(team_id: str) -> dict[str, Any]:
        """Stop relaying one workspace (managed relay). Cloud routing row deleted
        best-effort, local per-team token removed, gateway hot-reloaded."""
        return await manager.disconnect_slack_workspace(team_id)

    @app.get("/v1/connectors/slack/status")
    async def slack_status() -> dict[str, Any]:
        """Slack health, three layers: relay socket / cloud sign-in / per-team tokens."""
        return manager.slack_status()

    @app.post("/v1/connectors/github/installations/{installation_id}/disconnect")
    async def github_installation_disconnect(installation_id: str) -> dict[str, Any]:
        """Stop relaying one GitHub App installation (managed relay). Cloud
        routing rows deleted best-effort, local profile removed, gateway
        hot-reloaded."""
        return await manager.disconnect_github_installation(installation_id)

    @app.get("/v1/connectors/github/status")
    async def github_status() -> dict[str, Any]:
        """GitHub health: relay socket / cloud sign-in / per-installation tokens."""
        return manager.github_status()

    @app.post("/v1/connectors/gmail/accounts/{email}/disconnect")
    async def gmail_account_disconnect(email: str) -> dict[str, Any]:
        """Drop ONE mailbox (cloud metadata best-effort first, like a full
        disconnect); the default pointer moves to the next account."""
        from .. import cloud
        from ..config import load_config
        from ..connectors import gmail_accounts

        profile_key = gmail_accounts.PREFIX + email.strip().lower()
        await asyncio.to_thread(
            lambda: cloud.cloud_disconnect(
                manager.secrets, load_config(), "gmail", profile_key=profile_key
            )
        )
        return gmail_accounts.disconnect_account(manager.secrets, email)

    @app.post("/v1/connectors/gmail/accounts/{email}/default")
    def gmail_account_default(email: str) -> dict[str, Any]:
        from ..connectors import gmail_accounts

        return gmail_accounts.set_default(manager.secrets, email)

    @app.patch("/v1/connectors/gmail/filters")
    def gmail_filters(body: dict) -> dict[str, Any]:
        """Replace the "Never show agents" lists. Enforced in the local tool
        layer; agents see silent omissions, the user sees counts + audit."""
        from ..connectors import gmail_accounts

        senders = body.get("senders") if isinstance(body, dict) else None
        labels = body.get("labels") if isinstance(body, dict) else None
        if senders is not None and not isinstance(senders, list):
            return {"ok": False, "error": "senders must be a list"}
        if labels is not None and not isinstance(labels, list):
            return {"ok": False, "error": "labels must be a list"}
        return gmail_accounts.set_filters(manager.secrets, senders, labels)

    @app.post("/v1/connectors/google_calendar/accounts/{email}/disconnect")
    async def gcal_account_disconnect(email: str) -> dict[str, Any]:
        """Drop ONE Google Calendar account (cloud metadata best-effort first);
        the default pointer moves to the next account."""
        from .. import cloud
        from ..config import load_config
        from ..connectors import gcal_accounts

        profile_key = gcal_accounts.PREFIX + email.strip().lower()
        await asyncio.to_thread(
            lambda: cloud.cloud_disconnect(
                manager.secrets,
                load_config(),
                "google_calendar",
                profile_key=profile_key,
            )
        )
        return gcal_accounts.disconnect_account(manager.secrets, email)

    @app.post("/v1/connectors/google_calendar/accounts/{email}/default")
    def gcal_account_default(email: str) -> dict[str, Any]:
        from ..connectors import gcal_accounts

        return gcal_accounts.set_default(manager.secrets, email)

    @app.post("/v1/connectors/hubspot/portals/{hub_id}/disconnect")
    async def hubspot_portal_disconnect(hub_id: str) -> dict[str, Any]:
        from .. import cloud
        from ..config import load_config
        from ..connectors import hubspot_portals

        profile_key = hubspot_portals.PREFIX + hub_id.strip()
        await asyncio.to_thread(
            lambda: cloud.cloud_disconnect(
                manager.secrets, load_config(), "hubspot", profile_key=profile_key
            )
        )
        return hubspot_portals.disconnect_portal(manager.secrets, hub_id)

    @app.post("/v1/connectors/hubspot/portals/{hub_id}/default")
    def hubspot_portal_default(hub_id: str) -> dict[str, Any]:
        from ..connectors import hubspot_portals

        return hubspot_portals.set_default(manager.secrets, hub_id)

    @app.post("/v1/connectors/{name}/accounts/{account_id}/disconnect")
    async def account_disconnect(name: str, account_id: str) -> dict[str, Any]:
        """Generic per-account disconnect for account-patterned connectors
        (batch 2+). Gmail/Calendar keep their specific email routes."""
        from .. import cloud
        from ..config import load_config
        from ..connectors import accounts

        if not accounts.is_account_connector(name):
            return {"ok": False, "error": "not a multi-account connector"}
        _id, profile_key, profile = accounts.resolve(manager.secrets, name, account_id)
        if profile and profile.get("managed"):
            await asyncio.to_thread(
                lambda: cloud.cloud_disconnect(
                    manager.secrets, load_config(), name, profile_key=profile_key
                )
            )
        return accounts.disconnect_account(manager.secrets, name, account_id)

    @app.post("/v1/connectors/{name}/accounts/{account_id}/default")
    def account_default(name: str, account_id: str) -> dict[str, Any]:
        from ..connectors import accounts

        if not accounts.is_account_connector(name):
            return {"ok": False, "error": "not a multi-account connector"}
        return accounts.set_default(manager.secrets, name, account_id)

    @app.patch("/v1/connectors/hubspot/hidden-fields")
    def hubspot_hidden_fields(body: dict) -> dict[str, Any]:
        """Replace the hidden-fields denylist (property names stripped from every
        record agents read — model-facing policy, not a human ACL)."""
        from ..connectors import hubspot_portals

        fields = body.get("hidden_fields") if isinstance(body, dict) else None
        if not isinstance(fields, list):
            return {"ok": False, "error": "hidden_fields must be a list"}
        return hubspot_portals.set_hidden_fields(manager.secrets, fields)

    @app.post("/v1/connectors/{name}/unauthorized/{item_id}")
    async def connector_unauthorized_resolve(
        name: str, item_id: str, body: dict
    ) -> dict[str, Any]:
        # Resolve a parked unauthorized message: dismiss / allow / allow_deliver (§19).
        action = str((body or {}).get("action", "")).strip()
        return await manager.resolve_unauthorized(name, item_id, action)

    # -- smjworker Cloud: sign-in + managed one-click connect ---------------
    # All optional: the app is fully functional signed out (manual token paste
    # stays available for every connector, before and after sign-in).

    @app.get("/v1/cloud/status")
    def cloud_status() -> dict[str, Any]:
        from .. import cloud

        return {
            **cloud.status(manager.secrets),
            "telemetry_enabled": cloud.telemetry_enabled(manager.secrets),
        }

    @app.post("/v1/cloud/telemetry")
    def cloud_telemetry(body: dict) -> dict[str, Any]:
        """The Phase 5 opt-out toggle. Local preference only — signed-out users
        send nothing regardless of this value."""
        from .. import cloud

        return cloud.set_telemetry_enabled(
            manager.secrets, bool((body or {}).get("enabled", True))
        )

    @app.post("/v1/cloud/login")
    def cloud_login() -> dict[str, Any]:
        """Start browser sign-in. The sidecar opens the system browser itself
        (works identically under Tauri and plain-browser dev)."""
        import webbrowser

        from .. import cloud
        from ..config import load_config

        out = cloud.begin_login(load_config())
        webbrowser.open(out["authorize_url"])
        return {"ok": True, "authorize_url": out["authorize_url"]}

    @app.post("/v1/cloud/logout")
    def cloud_logout() -> dict[str, Any]:
        from .. import cloud

        return cloud.logout(manager.secrets)

    @app.get("/auth/callback")
    async def cloud_auth_callback(code: str = "", state: str = "", error: str = ""):
        from fastapi.responses import HTMLResponse

        from .. import cloud
        from ..config import load_config

        signin_failed_detail = (
            "Close this tab and try signing in again from smjworker."
        )
        if error:
            return HTMLResponse(
                _browser_page(
                    "Sign-in failed", signin_failed_detail, ok=False, error=error
                ),
                status_code=400,
            )
        result = await asyncio.to_thread(
            lambda: cloud.complete_login(manager.secrets, load_config(), code, state)
        )
        if not result.get("ok"):
            return HTMLResponse(
                _browser_page(
                    "Sign-in failed",
                    signin_failed_detail,
                    ok=False,
                    error=result.get("error", ""),
                ),
                status_code=400,
            )

        # Restore managed connections in the background: best-effort metadata work
        # that must not hold the "Signed in" page (or the GUI's signed-in flip)
        # hostage to another broker round trip. Restored GitHub installs hot-add
        # the gateway so the relay connects without a restart.
        async def _restore_connections() -> None:
            # Two separate try/excepts so a failure is at least logged under a
            # message that says which remedy applies: a sync failure means
            # connections weren't restored at all (nothing to reload), a refresh
            # failure means they WERE restored but the gateway is still running on
            # stale wiring until the user reconnects by hand or restarts.
            try:
                out = await asyncio.to_thread(
                    lambda: cloud.sync_connections(manager.secrets, load_config())
                )
            except Exception:
                logger.warning(
                    "cloud sign-in: restoring managed connections failed",
                    exc_info=True,
                )
                return  # sign-in stands; the user can still connect by hand
            if out.get("restored"):
                try:
                    await manager.refresh_gateway()
                except Exception:
                    logger.warning(
                        "cloud sign-in: gateway reload after connection restore "
                        "failed",
                        exc_info=True,
                    )

        manager.spawn_background(_restore_connections())
        return HTMLResponse(
            _browser_page(
                "Signed in",
                "You're signed in to smjworker Cloud. "
                "You can close this tab and return to smjworker.",
            )
        )

    @app.post("/v1/relay/login")
    def relay_login() -> dict[str, Any]:
        """Start Gemini-relay sign-in (Cloudflare Access one-time PIN). The sidecar opens
        the system browser itself, same as cloud sign-in above."""
        import webbrowser

        from .. import relay_auth
        from ..config import load_config

        out = relay_auth.begin_login(load_config())
        if out.get("ok"):
            webbrowser.open(out["login_url"])
        return out

    @app.get("/v1/relay/status")
    async def relay_status(verify: int = 0) -> dict[str, Any]:
        """Local view by default; `?verify=1` also asks the relay whether the token still
        resolves, which is how a revoked colleague finds out."""
        from .. import relay_auth

        return await asyncio.to_thread(
            lambda: relay_auth.status(manager.secrets, verify=bool(verify))
        )

    @app.post("/v1/relay/logout")
    async def relay_logout() -> dict[str, Any]:
        from .. import relay_auth

        return await asyncio.to_thread(lambda: relay_auth.logout(manager.secrets))

    @app.get("/relay/callback")
    async def relay_auth_callback(code: str = "", state: str = "", error: str = ""):
        # Loopback landing for the relay sign-in flow (relay_auth.py). Browser-facing:
        # returns the same styled card as the cloud/connector callbacks, in Chinese to match
        # the Cloudflare Access login pages the colleague just came through.
        from fastapi.responses import HTMLResponse

        from .. import relay_auth

        failed_detail = "关掉这个标签页，回 smjworker 重新点一次「登录」。"
        if error:
            return HTMLResponse(
                _browser_page("登录失败", failed_detail, ok=False, error=error, company=True),
                status_code=400,
            )
        result = await asyncio.to_thread(
            lambda: relay_auth.deliver_callback(manager.secrets, code, state)
        )
        if not result.get("ok"):
            return HTMLResponse(
                _browser_page(
                    "登录失败",
                    failed_detail,
                    ok=False,
                    error=result.get("error", ""),
                    company=True,
                ),
                status_code=400,
            )
        # Signing in is what makes the relay answer `/v1beta/models` at all: pull the
        # catalog now, rather than leaving a "not signed in" failure recorded minutes ago
        # to sit out its retry window while Settings shows the built-in list.
        manager.kick_catalog_refresh("gemini")
        who = result.get("name") or result.get("email") or ""
        return HTMLResponse(
            _browser_page(
                "已登录",
                f"{who}，你已经登录 smjworker 中转，可以关掉这个标签页回到 smjworker 了。",
                company=True,
            )
        )

    @app.post("/v1/aigw/login")
    def aigw_login(body: Optional[dict] = None) -> dict[str, Any]:
        """Start AI Gateway sign-in (Cloudflare Access Managed OAuth).

        No callback route here, unlike the relay above: Cloudflare pins the redirect URI
        down to its port and the packaged sidecar's port is random, so `aigw_auth` runs its
        own one-shot listener on a registered port and this endpoint only opens the
        browser. The pane then polls `/v1/aigw/status`.
        """
        import webbrowser

        from .. import aigw_auth

        out = aigw_auth.begin_login(
            manager.secrets, str((body or {}).get("base_url") or "")
        )
        if out.get("ok"):
            webbrowser.open(out["login_url"])
        return out

    @app.get("/v1/aigw/status")
    async def aigw_status() -> dict[str, Any]:
        from .. import aigw_auth

        return await asyncio.to_thread(lambda: aigw_auth.status(manager.secrets))

    @app.post("/v1/aigw/logout")
    async def aigw_logout() -> dict[str, Any]:
        from .. import aigw_auth

        def _logout() -> dict[str, Any]:
            out = aigw_auth.logout(manager.secrets)
            # The gateway's models stop being callable the moment its login goes; a
            # default left on one of them would block sending everywhere.
            manager._forget_model_catalog("aigw")
            manager._refresh_provider("aigw")
            manager.ensure_default_model_available()
            return out

        return await asyncio.to_thread(_logout)

    @app.post("/v1/connectors/{name}/connect-managed")
    async def connector_connect_managed(
        name: str, body: Optional[dict] = None
    ) -> dict[str, Any]:
        """One-click managed OAuth (requires cloud sign-in). Opens the provider
        consent page in the system browser; the broker's callback page will
        form-POST the tokens to /oauth/callback below. `access` picks a consent
        tier by NAME (e.g. hubspot read | write) — the broker owns the scopes."""
        import webbrowser

        from .. import cloud
        from ..config import load_config
        from ..connectors.descriptors import get_descriptor

        d = get_descriptor(name)
        if d is not None and d.managed_paused:
            # GUI shows the Coming-soon state; this guard covers stale GUIs/API callers.
            return {
                "ok": False,
                "error": f"one-click connect for {d.title} is coming soon — connect manually for now",
            }
        access = str((body or {}).get("access") or "")
        flow = str((body or {}).get("flow") or "")  # github: "" install | "authorize"
        out = await asyncio.to_thread(
            lambda: cloud.begin_managed_connect(
                manager.secrets, load_config(), name, access=access, flow=flow
            )
        )
        if out.get("ok"):
            webbrowser.open(out["authorize_url"])
        return out

    @app.post("/oauth/callback")
    async def managed_oauth_callback(request: Request) -> Any:
        from fastapi.responses import HTMLResponse

        from .. import cloud
        from ..connectors.setup import (
            managed_connect_connector,
            managed_connect_slack_install,
        )

        form = await request.form()
        data = {k: str(v) for k, v in form.items()}
        connector = data.get("connector", "")
        if not cloud.consume_managed_state(data.get("app_state", "")):
            return HTMLResponse(
                _browser_page(
                    "Connection failed",
                    _CONNECT_FAILED_DETAIL,
                    ok=False,
                    error="unknown or expired connection attempt",
                ),
                status_code=400,
            )
        if data.get("error"):
            return HTMLResponse(
                _browser_page(
                    "Connection failed",
                    _CONNECT_FAILED_DETAIL,
                    ok=False,
                    error=data["error"],
                ),
                status_code=400,
            )
        # Managed GitHub deliberately carries NO token fields — the loopback POST
        # is routing metadata only (installation tokens are minted on demand,
        # github-relay-spec §4) — so its branch precedes the access_token check.
        if connector == "github" and data.get("installation_id"):
            from ..connectors.github_installs import managed_connect_install

            result = managed_connect_install(manager.secrets, data)
            if result.get("ok"):
                await manager.refresh_gateway()  # hot-add, like a workspace
            if not result.get("ok"):
                return HTMLResponse(
                    _browser_page(
                        "Connection failed",
                        _CONNECT_FAILED_DETAIL,
                        ok=False,
                        error=result.get("error", ""),
                    ),
                    status_code=400,
                )
            return HTMLResponse(
                _browser_page(
                    "GitHub connected",
                    "You can close this tab and return to smjworker.",
                    connector="github",
                )
            )
        if not connector or not data.get("access_token"):
            return HTMLResponse(
                _browser_page(
                    "Connection failed",
                    _CONNECT_FAILED_DETAIL,
                    ok=False,
                    error="missing fields",
                ),
                status_code=400,
            )
        # Managed Slack is multi-workspace + relay: store the per-team bot token
        # and flip to relay mode, rather than the single-token connector path.
        if connector == "slack" and data.get("team_id"):
            result = managed_connect_slack_install(manager.secrets, data)
            if result.get("ok"):
                # Hot-add: rebuild the gateway so the new workspace's token loads
                # (and the relay socket opens on a first-ever install) right away.
                await manager.refresh_gateway()
        elif connector == "gmail":
            # Multi-account: each sign-in lands in its own gmail:account:<email>
            # profile; the first becomes the default mailbox.
            from ..connectors import gmail_accounts

            result = gmail_accounts.managed_connect_account(
                manager.secrets, cloud.managed_profile_from_callback(data)
            )
        elif connector == "google_calendar":
            # Multi-account, same shape as gmail: google_calendar:account:<email>.
            from ..connectors import gcal_accounts

            result = gcal_accounts.managed_connect_account(
                manager.secrets, cloud.managed_profile_from_callback(data)
            )
        elif connector == "hubspot" and data.get("hub_id"):
            # Multi-portal: keyed by hub_id (broker sends it like Slack's team_id).
            from ..connectors import hubspot_portals

            profile = cloud.managed_profile_from_callback(data)
            profile["hub_id"] = data.get("hub_id", "")
            if data.get("sandbox"):
                profile["sandbox"] = True
            result = hubspot_portals.managed_connect_portal(manager.secrets, profile)
        else:
            result = managed_connect_connector(
                manager.secrets, connector, cloud.managed_profile_from_callback(data)
            )
        if not result.get("ok"):
            return HTMLResponse(
                _browser_page(
                    "Connection failed",
                    _CONNECT_FAILED_DETAIL,
                    ok=False,
                    error=result.get("error", ""),
                ),
                status_code=400,
            )
        return HTMLResponse(
            _browser_page(
                f"{_connector_title(connector)} connected",
                "You can close this tab and return to smjworker.",
                connector=connector,
            )
        )

    @app.patch("/v1/connectors/{name}/tools")
    def connector_tools_patch(name: str, body: dict) -> dict[str, Any]:
        enabled = (body or {}).get("enabled")
        if not isinstance(enabled, dict):
            return {"ok": False, "error": "enabled map required"}
        return manager.update_connector_tools(name, enabled)

    @app.post("/v1/connectors/{name}/allow")
    def connector_allow(name: str, body: dict) -> dict[str, Any]:
        # `team_id` scopes the edit to one workspace (managed relay); absent → flat list.
        # `name` (optional) seeds the people directory so a directory-picked user's
        # chip shows their display name before they've ever sent a message.
        return manager.allow_user(
            name,
            str(body.get("user_id", "")),
            str(body.get("team_id", "")) or None,
            display_name=str(body.get("name", "")),
        )

    @app.get("/v1/connectors/slack/workspaces/{team_id}/directory")
    async def slack_directory(
        team_id: str, q: str = "", limit: int = 25
    ) -> dict[str, Any]:
        """Workspace member roster for the people picker (team_id "default" =
        the manual Socket-Mode workspace). Cached locally; never leaves this machine."""
        from ..connectors import slack_directory as roster

        return await asyncio.to_thread(
            lambda: roster.list_members(manager.secrets, team_id, q, limit)
        )

    @app.get("/v1/connectors/slack/workspaces/{team_id}/channels")
    async def slack_channels(
        team_id: str, q: str = "", limit: int = 25
    ) -> dict[str, Any]:
        """Channel roster for the channel typeahead: all public channels, private
        ones only where the bot is a member (Slack API constraint)."""
        from ..connectors import slack_directory as roster

        return await asyncio.to_thread(
            lambda: roster.list_channels(manager.secrets, team_id, q, limit)
        )

    @app.post("/v1/connectors/{name}/disallow")
    def connector_disallow(name: str, body: dict) -> dict[str, Any]:
        return manager.disallow_user(
            name, str(body.get("user_id", "")), str(body.get("team_id", "")) or None
        )

    @app.post("/v1/connectors/slack/approval-owners/add")
    def slack_approval_owner_add(body: dict) -> dict[str, Any]:
        return manager.set_slack_approval_owner(
            str(body.get("user_id", "")),
            add=True,
            display_name=str(body.get("name", "")),
        )

    @app.post("/v1/connectors/slack/approval-owners/remove")
    def slack_approval_owner_remove(body: dict) -> dict[str, Any]:
        return manager.set_slack_approval_owner(
            str(body.get("user_id", "")), add=False
        )

    @app.post("/v1/connectors/telegram/approval-owners/add")
    def telegram_approval_owner_add(body: dict) -> dict[str, Any]:
        return manager.set_telegram_approval_owner(
            str(body.get("user_id", "")),
            add=True,
            display_name=str(body.get("name", "")),
        )

    @app.post("/v1/connectors/telegram/approval-owners/remove")
    def telegram_approval_owner_remove(body: dict) -> dict[str, Any]:
        return manager.set_telegram_approval_owner(
            str(body.get("user_id", "")), add=False
        )

    # -- audit / browser observability ------------------------------------------
    @app.get("/v1/audit")
    def audit_list(
        limit: int = 100,
        session_id: str | None = None,
        connector: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "events": manager.list_audit(
                limit=limit, session_id=session_id, connector=connector, tool=tool, call_id=call_id
            )
        }

    @app.get("/v1/browser/state")
    def browser_state_get() -> dict[str, Any]:
        return manager.browser_state()

    @app.post("/v1/browser/screenshot")
    def browser_screenshot_post() -> dict[str, Any]:
        return manager.browser_screenshot()

    @app.post("/v1/browser/close")
    def browser_close_post() -> dict[str, Any]:
        return manager.browser_close()

    # -- web search -------------------------------------------------------------
    @app.get("/v1/web-search")
    def web_search_get() -> dict[str, Any]:
        return manager.get_web_search()

    def _web_search_reply(result: dict[str, Any]) -> Any:
        # Settings routes: a refusal is a 400 with a plain message, never a key.
        if result.get("ok"):
            return result
        return JSONResponse({"ok": False, "error": result.get("error", "")}, status_code=400)

    @app.post("/v1/web-search")
    def web_search_set(body: dict) -> Any:
        provider = (body or {}).get("provider", "")
        if not provider:
            return _web_search_reply({"ok": False, "error": "provider required"})
        return _web_search_reply(manager.set_web_search(provider))

    @app.put("/v1/web-search/keys/{name}")
    def web_search_key_put(name: str, body: dict) -> Any:
        return _web_search_reply(
            manager.set_web_search_key(name, str((body or {}).get("api_key", "")))
        )

    @app.delete("/v1/web-search/keys/{name}")
    def web_search_key_delete(name: str) -> Any:
        return _web_search_reply(manager.clear_web_search_key(name))

    @app.post("/v1/web-search/fetch-via-provider")
    def web_search_fetch_via_provider(body: dict) -> Any:
        return _web_search_reply(
            manager.set_fetch_via_provider(bool((body or {}).get("enabled", False)))
        )

    # -- model providers (OpenAI, Ollama, …) ------------------------------------
    @app.get("/v1/providers")
    def providers_get() -> list[dict[str, Any]]:
        return manager.get_providers()

    @app.post("/v1/providers")
    def providers_set(body: dict) -> dict[str, Any]:
        name = (body or {}).get("name", "")
        if not name:
            return {"ok": False, "error": "name required"}
        return manager.set_provider(name, (body or {}).get("fields"))

    @app.delete("/v1/providers/{name}")
    def providers_remove(name: str) -> dict[str, Any]:
        return manager.remove_provider(name)

    @app.post("/v1/providers/verify")
    async def providers_verify(body: dict) -> dict[str, Any]:
        # Live read-only credential check (sync httpx) — run off the event loop.
        name = (body or {}).get("name", "") or "openai"
        return await asyncio.to_thread(
            manager.verify_provider, name, (body or {}).get("fields")
        )

    @app.post("/v1/providers/{name}/models/refresh")
    async def providers_models_refresh(name: str) -> dict[str, Any]:
        # Settings ▸ Models "Refresh" button — same off-event-loop treatment as verify.
        return await asyncio.to_thread(manager.refresh_model_catalog, name)

    @app.post("/v1/providers/openai-codex/signin")
    async def codex_signin() -> dict[str, Any]:
        # Opens the system browser and waits on the loopback callback — that can
        # take minutes, so it runs as a background task; the GUI polls the status
        # route for the flip (authorizing → signed_in | last_error). Same shape as
        # the MCP OAuth connect route.
        manager.begin_codex_signin()
        manager.spawn_background(manager.codex_signin())
        return {"ok": True, "started": True}

    @app.get("/v1/providers/openai-codex/status")
    def codex_status() -> dict[str, Any]:
        return manager.codex_status()

    @app.post("/v1/providers/openai-codex/signout")
    def codex_signout() -> dict[str, Any]:
        return manager.codex_signout()

    # -- settings (model API key) -----------------------------------------------
    @app.get("/v1/settings")
    def settings_get() -> dict[str, Any]:
        return manager.get_settings()

    @app.post("/v1/settings/model-key")
    def settings_set_model_key(body: dict) -> dict[str, Any]:
        return manager.set_model_key((body or {}).get("api_key", ""))

    @app.post("/v1/settings/default-model")
    def settings_set_default_model(body: dict) -> dict[str, Any]:
        return manager.set_default_model((body or {}).get("model", ""))

    @app.post("/v1/settings/models/add")
    def settings_models_add(body: dict) -> dict[str, Any]:
        return manager.add_model((body or {}).get("model", ""))

    @app.post("/v1/settings/models/remove")
    def settings_models_remove(body: dict) -> dict[str, Any]:
        return manager.remove_model((body or {}).get("model", ""))

    @app.post("/v1/settings/onboarded")
    def settings_set_onboarded(body: dict) -> dict[str, Any]:
        return manager.set_onboarded(bool((body or {}).get("value", True)))

    @app.post("/v1/settings/experimental-connectors")
    def settings_set_experimental(body: dict) -> dict[str, Any]:
        return manager.set_experimental_connectors(bool((body or {}).get("value")))

    @app.post("/v1/settings/surfaces")
    def settings_set_surfaces(body: dict) -> dict[str, Any]:
        b = body or {}
        return manager.set_surfaces(chat=b.get("chat"), code=b.get("code"))

    @app.post("/v1/settings/scratch-base")
    def settings_set_scratch_base(body: dict) -> dict[str, Any]:
        return manager.set_scratch_base(str((body or {}).get("path", "")))

    # Feature worktrees (Code coworker, 2026-11-07): the global defaults, and a per-repo
    # override keyed by the repo (any path inside it).
    @app.post("/v1/settings/worktrees")
    def settings_set_worktrees(body: dict) -> dict[str, Any]:
        return manager.set_worktree_settings(body or {})

    @app.post("/v1/settings/worktrees/repo")
    def settings_set_worktrees_repo(body: dict) -> dict[str, Any]:
        b = body or {}
        return manager.set_worktree_override(str(b.get("path", "")), b.get("settings") or {})

    @app.post("/v1/settings/nav-layout")
    def settings_set_nav_layout(body: dict) -> dict[str, Any]:
        return manager.set_nav_layout(str((body or {}).get("nav_layout", "")))

    @app.post("/v1/settings/sessions-peek")
    def settings_set_sessions_peek(body: dict) -> dict[str, Any]:
        # Sidebar: sessions shown per group before "Show more" (owner ask, 2026-07-03).
        return manager.set_sessions_peek((body or {}).get("sessions_peek", 5))

    @app.post("/v1/settings/context-bar")
    def settings_set_context_bar(body: dict) -> dict[str, Any]:
        # Composer: show the context-window fill bar, or just the popover (owner ask).
        return manager.set_context_bar((body or {}).get("context_bar", True))

    @app.post("/v1/settings/workspace-ignore")
    def settings_set_workspace_ignore(body: dict) -> dict[str, Any]:
        return manager.set_auto_workspace_ignore(
            (body or {}).get("auto_workspace_ignore", True)
        )

    @app.post("/v1/settings/auto-approve")
    def settings_set_auto_approve(body: dict) -> dict[str, Any]:
        # Auto-Approve feature flag (spec §1.5): when on, Mode.AUTO_APPROVE gets an LLM
        # reviewer. Takes effect on the next session build. Turning it off leaves any
        # shadow-eval setting alone (they are independent switches).
        return manager.set_auto_approve((body or {}).get("auto_approve", False))

    @app.post("/v1/settings/auto-approve-shadow")
    def settings_set_auto_approve_shadow(body: dict) -> dict[str, Any]:
        # Shadow evaluation (Part 6 step 3): the reviewer records what it WOULD decide on
        # every approval card while the human still decides. Independent of the live flag.
        return manager.set_auto_approve_shadow((body or {}).get("auto_approve_shadow", False))

    @app.post("/v1/settings/pdf")
    def settings_set_pdf(body: dict) -> dict[str, Any]:
        # Token savings (owner ask, 2026-07-17): fallback mode for models without native
        # PDF support + attach-time page/size thresholds.
        b = body or {}
        return manager.set_pdf_settings(
            fallback=b.get("pdf_fallback"),
            max_pages=b.get("pdf_max_pages"),
            max_mb=b.get("pdf_max_mb"),
        )

    @app.post("/v1/settings/compaction")
    def settings_set_compaction(body: dict) -> dict[str, Any]:
        # The only remaining compaction override is the summarizer-model pin ("" → the
        # session's own model). The trigger ratio is fixed (read-only in Settings) and the
        # absolute token cap is a config.toml / COWORKER_COMPACTION_CAP_TOKENS power-user
        # setting — the GUI no longer sends either, so they aren't forwarded here.
        b = body or {}
        return manager.set_compaction_settings(model=b.get("compaction_model"))

    @app.post("/v1/settings/guidance")
    def settings_set_guidance(body: dict) -> dict[str, Any]:
        # 开工前核对 (coworker/guidance.py): on/off + the diagnosis-model pin.
        b = body or {}
        return manager.set_guidance_settings(
            enabled=b.get("guidance_enabled"), model=b.get("guidance_model")
        )

    @app.post("/v1/settings/enhance")
    def settings_set_enhance(body: dict) -> dict[str, Any]:
        # Composer "Enhance prompt": the model pin ("" → the session's own model, which
        # also stays the fallback when the pinned model fails).
        return manager.set_enhance_settings(model=(body or {}).get("enhance_model"))

    @app.post("/v1/attachments/inspect-pdf")
    def attachments_inspect_pdf(body: dict) -> dict[str, Any]:
        # Attach-time page/size probe for the composer's threshold check. Local only.
        from ..pdf_support import inspect

        return inspect(str((body or {}).get("data_url", "")))

    # -- direct-message routing -------------------------------------------------
    @app.get("/v1/messaging/dm-route")
    def dm_route_get(platform: str = "") -> dict[str, Any]:
        # `platform` asks for one connector's route (falling back to the shared slot);
        # omitting it reads the shared slot itself.
        return {"dm_session": manager.dm_session(platform or None), "platform": platform}

    @app.post("/v1/messaging/dm-route")
    def dm_route_set(body: dict) -> dict[str, Any]:
        # A falsy session_id clears the designation (DMs then open one on next contact).
        body = body or {}
        return manager.set_dm_session(
            body.get("session_id", ""), platform=(body.get("platform") or None)
        )

    if os.environ.get("COWORKER_DEBUG_INJECT") == "1":
        # Dev-only (env-gated, localhost): feed a message through the real inbound path so the
        # messaging stack can be exercised without a live bot connection. Not registered otherwise.
        @app.post("/v1/_debug/inject_inbound")
        async def debug_inject_inbound(body: dict) -> dict[str, Any]:
            from ..connectors.base import MessageEvent, SessionSource

            event = MessageEvent(
                text=str((body or {}).get("text", "")),
                source=SessionSource(
                    platform=str(body.get("platform", "slack")),
                    chat_id=str(body.get("chat_id", "C0BD7KZ1AH5")),
                    user_id=str(body.get("user_id", "U07JK68S4BH")),
                    user_name=str(body.get("user_name", "tester")),
                    chat_type=str(body.get("chat_type", "channel")),
                    chat_name=str(body.get("chat_name", "")) or None,
                    thread_id=str(body.get("thread_ts", "")) or None,
                    team_id=str(body.get("team_id", "")) or None,
                ),
                message_id=str(body.get("ts", "")) or None,
                # §31 mention router: the flag is normally computed from the raw Slack text
                # at mapping time; the injector sets it directly.
                mentions_me=bool(body.get("mentions_me")),
            )
            await manager._dispatch_inbound(event)
            return {"ok": True}

    # -- automations (scheduled tasks) ------------------------------------------
    @app.get("/v1/automations")
    def automations_list() -> dict[str, Any]:
        return manager.list_automations()

    @app.post("/v1/automations")
    def automations_create(body: dict) -> dict[str, Any]:
        return manager.create_automation(body or {})

    @app.get("/v1/automations/{task_id}")
    def automation_get(task_id: str) -> dict[str, Any]:
        return manager.get_automation(task_id)

    @app.patch("/v1/automations/{task_id}")
    def automation_update(task_id: str, body: dict) -> dict[str, Any]:
        return manager.update_automation(task_id, body or {})

    @app.delete("/v1/automations/{task_id}")
    def automation_delete(task_id: str) -> dict[str, Any]:
        return manager.delete_automation(task_id)

    @app.post("/v1/automations/{task_id}/seen")
    def automations_seen(task_id: str) -> dict[str, Any]:
        return manager.mark_automation_seen(task_id)

    @app.post("/v1/automations/{task_id}/run")
    def automation_run(task_id: str) -> dict[str, Any]:
        # Prepare a live manual run; the GUI opens the returned session and drives it.
        return manager.prepare_manual_run(task_id)

    @app.post("/v1/automations/{task_id}/runs/{run_id}/finalize")
    def automation_run_finalize(task_id: str, run_id: str) -> dict[str, Any]:
        return manager.finalize_manual_run(task_id, run_id)

    @app.websocket("/ws/session/{session_id}")
    async def ws_session(ws: WebSocket, session_id: str) -> None:
        if not _websocket_authenticated(ws):
            await ws.close(code=1008)
            return
        # CORS never gates WebSockets, so a cross-site page could otherwise open this socket
        # and drive the session into tool calls. Reject a disallowed browser Origin before
        # accepting the handshake (1008 = policy violation).
        if not _origin_allowed(ws.headers.get("origin")):
            await ws.close(code=1008)
            return
        await ws.accept(subprotocol="openworker" if api_token else None)
        agent = ws.query_params.get("agent") or "code"

        # All four interactive prompts (approval / question / directory / plan) are parked as Inbox
        # items and awaited via inbox.wait — so they survive a dropped socket (redelivered on
        # reconnect) and can be resolved from any surface. `visibility` decides where they SHOW:
        # Unattended → the cross-session Inbox; attended → inline in this session only. The agent
        # stays blocked until the item is resolved (live WS response, REST, or a bound channel).
        def _visibility() -> str:
            return (
                VIS_INBOX
                if manager.unattended.is_unattended(session_id)
                else VIS_INLINE
            )

        async def _mirror(item) -> None:
            # Called for EVERY parked prompt, attended or not — `mirror_inbox_item` owns the
            # per-transport visibility rule now: the bound channel still takes unattended items
            # only, while a WeChat peer bound to this session gets the card either way (they are
            # on their phone, where the inline card this socket just drew is invisible).
            await manager.mirror_inbox_item(item)

        def _route() -> str:
            return manager.inbox_routing.route_for(session_id, agent)

        async def approver(_request) -> ApprovalOutcome:
            # The engine has already emitted PERMISSION_REQUIRED (the live inline card). Park the
            # item so the answer can also come from the Inbox / a reconnect / after a restart.
            item = manager.inbox.add_approval(
                session_id,
                f"Run `{_request.tool_name}`?",
                body="\n".join(
                    p
                    for p in (
                        (getattr(_request, "reason", "") or "").strip(),
                        args_preview(getattr(_request, "arguments", None)),
                    )
                    if p
                ),
                inbox=_route(),
                visibility=_visibility(),
                # Automation-run context (manual "Run now" rides this socket): lets the
                # card offer the task-persistent "Allow every time" (§25). {} elsewhere.
                data=manager.approval_prompt_data(session_id, _request),
                tool_call_id=getattr(_request, "tool_call_id", None),
            )
            if (
                item.state == "pending"
            ):  # freshly raised (not a durable-resume re-raise)
                manager.persist_session(
                    session_id
                )  # the pending tool call is now on disk
                await _mirror(item)
            resolution = await manager.inbox.wait(item.id)
            # Accept every vocabulary: the live card sends once/always_tool/always_command/
            # always_task/deny; the Inbox / a channel send allow/always/deny.
            return manager.approval_outcome(resolution, _request, session_id)

        async def question_asker(args: dict, tool_call_id=None) -> dict:
            # ask_user (engine does NOT emit the event — we do, only when attended).
            from ..tools.ask import answer_result, question_item_fields

            fields = question_item_fields(
                args, preflight=str(tool_call_id or "").startswith(PREFLIGHT_ID_PREFIX)
            )
            if fields is None:  # engine guards too; belt-and-braces
                return {"answer": "", "error": "no question"}
            item = manager.inbox.add_question(
                session_id,
                inbox=_route(),
                visibility=_visibility(),
                tool_call_id=tool_call_id,
                **fields,
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
                if item.visibility != VIS_INBOX:
                    await ws.send_json(
                        {
                            "type": "question_requested",
                            "data": {
                                "question": item.title,
                                "options": item.options,
                                "allow_text": item.allow_text,
                                "multi": item.multi,
                                "header": item.header,
                                "questions": item.questions,
                                # 开工前核对: the card wears its title + the skip button.
                                "preflight": bool((item.data or {}).get("preflight")),
                            },
                        }
                    )
            return answer_result(item.questions, await manager.inbox.wait(item.id))

        async def tool_requester(args: dict, tool_call_id=None) -> dict:
            """Park a TOOL_REQUESTED prompt, then install the PINNED build if approved.

            Declining is a first-class outcome: the agent is told to fall back and disclose
            the gap rather than drop the check (OPE-85). Installs only ever come from the
            pinned registry with its digest verified — an approval is consent to install
            THAT artifact, not licence to fetch whatever a prompt asked for.
            """
            name = str(args.get("name", "")).strip()
            info = toolchain.describe(name)
            if not info:
                # Not in the pinned catalog: never show an install card that can only
                # end in "no pinned build" AFTER approval (owner-hit 2026-08-20 — agents
                # routed ordinary brew/pip installs through the card). Steer to the
                # shell, which has its own approval flow.
                return {
                    "installed": False,
                    "error": (
                        f"'{name}' is not in the pinned tool catalog "
                        f"({', '.join(sorted(toolchain.MANAGED))}). Install it yourself "
                        "with the shell (brew/pip/…, subject to the normal command "
                        "approval), or proceed without it and note the gap."
                    ),
                }
            item = manager.inbox.add_tool_request(
                session_id,
                f"Install {name}?" if name else "Install a tool?",
                body=str(args.get("reason", "")),
                inbox=_route(),
                visibility=_visibility(),
                data={
                    "tool": name,
                    "installable": bool(info),
                    "version": (info or {}).get("version", ""),
                    "summary": (info or {}).get("summary", ""),
                    "url": (info or {}).get("url", ""),
                    "source": (info or {}).get("source", ""),
                },
                tool_call_id=tool_call_id,
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
            resp = _parse_json(await manager.inbox.wait(item.id))  # {approved}
            if not resp.get("approved"):
                return {
                    "installed": False,
                    "reason": "the user declined to install it",
                }
            if not info:
                return {
                    "installed": False,
                    "error": f"no pinned build of {name} is available for this platform",
                }
            try:
                path = await asyncio.to_thread(toolchain.install, name)
            except Exception as exc:  # noqa: BLE001 - surfaced to the agent verbatim
                return {"installed": False, "error": str(exc)}
            return {"installed": True, "path": path, "version": info["version"]}

        async def directory_requester(args: dict, tool_call_id=None) -> dict:
            # The engine has already emitted DIRECTORY_REQUESTED. Park, await, then apply the grant.
            item = manager.inbox.add_directory(
                session_id,
                "Grant access to a folder?",
                body=str(args.get("reason", "")),
                inbox=_route(),
                visibility=_visibility(),
                data={
                    "path": str(args.get("path", "")),
                    "writable": bool(args.get("writable", False)),
                    "primary": bool(args.get("primary", False)),
                },
                tool_call_id=tool_call_id,
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
            resp = _parse_json(
                await manager.inbox.wait(item.id)
            )  # {granted, path, writable}
            if not resp.get("granted"):
                return {"granted": False, "reason": "the user declined the request"}
            path = (resp.get("path") or args.get("path") or "").strip()
            if not path:
                return {"granted": False, "error": "no directory was provided"}
            writable = bool(resp.get("writable", args.get("writable", False)))
            if bool(args.get("primary", False)):
                # Root promotion (workspace-scratch-design.md §5) — the shell cd inside
                # is blocking, keep it off the event loop.
                promo = await asyncio.to_thread(
                    manager.promote_workspace, session_id, path
                )
                if promo.get("ok"):
                    return {
                        "granted": True,
                        "path": promo["path"],
                        "writable": True,
                        "primary": True,
                        "note": (
                            "This folder is now the session's workspace. For the rest "
                            "of this turn, address it by absolute path."
                        ),
                    }
                # Promotion refused (e.g. the session already has a workspace): still
                # honor the grant as a plain additional folder.
                res = manager.add_root(session_id, path, writable)
                if not res.get("ok"):
                    return {
                        "granted": False,
                        "error": promo.get("error", "could not promote"),
                    }
                return {
                    "granted": True,
                    "path": path,
                    "writable": writable,
                    "primary": False,
                    "note": promo.get("error", "")
                    + " — granted as an additional folder instead",
                }
            res = manager.add_root(session_id, path, writable)
            if not res.get("ok"):
                return {
                    "granted": False,
                    "error": res.get("error", "could not grant access"),
                }
            primary = next(
                (
                    r
                    for r in res.get("roots", [])
                    if r.get("path")
                    and Path(r["path"]).expanduser().resolve()
                    == Path(path).expanduser().resolve()
                ),
                None,
            )
            return {
                "granted": True,
                "path": (primary or {}).get("path", path),
                "writable": writable,
            }

        async def plan_approver(_args: dict, tool_call_id=None) -> dict:
            # The engine has already emitted PLAN_PROPOSED. Park, await the verdict.
            body = str(_args.get("plan", ""))
            steps = _args.get("steps") if isinstance(_args.get("steps"), list) else None
            if steps:
                # OPE-237 (auto-approve): the steps being approved, in the Inbox body too.
                from ..plan_steps import steps_text

                body = "\n\n".join(part for part in (body, steps_text(steps)) if part)
            item = manager.inbox.add_plan(
                session_id,
                "Approve the plan?",
                body=body,
                inbox=_route(),
                visibility=_visibility(),
                tool_call_id=tool_call_id,
                **({"data": {"steps": steps}} if steps else {}),
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
            resp = _parse_json(
                await manager.inbox.wait(item.id)
            )  # {approved, mode, feedback}
            if not resp.get("approved"):
                return {
                    "approved": False,
                    "feedback": resp.get("feedback") or "the user rejected the plan",
                }
            return {"approved": True, "mode": resp.get("mode") or "interactive"}

        async def team_approver(_args: dict, tool_call_id=None) -> dict:
            # The staffing gate. The engine already emitted TEAM_PROPOSED; park an
            # Inbox item as the durable resolution vehicle, wait for the verdict, and
            # on approval PRE-SPAWN the team (create_team fails closed on non-worker
            # personas, so a bad roster reads as a rejection with the reason).
            members = _args.get("members") or []
            roster = "\n".join(
                f"- {m.get('persona', '?')}"
                + (f" · {m['model']}" if m.get("model") else "")
                + (f" — {m['reason']}" if m.get("reason") else "")
                for m in members
                if isinstance(m, dict)
            )
            item = manager.inbox.add_plan(
                session_id,
                "Create this team?",
                body=roster,
                inbox=_route(),
                visibility=_visibility(),
                tool_call_id=tool_call_id,
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
            resp = _parse_json(await manager.inbox.wait(item.id))
            if not resp.get("approved"):
                return {
                    "approved": False,
                    "feedback": resp.get("feedback") or "the user declined this roster",
                }
            # The gate checkbox is the USER's call: an explicit enable_chat in the
            # response overrides whatever the lead proposed.
            enable_chat = bool(
                resp["enable_chat"]
                if "enable_chat" in resp
                else _args.get("enable_chat", False)
            )
            return manager.create_team(
                session_id,
                [m for m in members if isinstance(m, dict)],
                enable_chat=enable_chat,
            )

        async def items_approver(_args: dict, tool_call_id=None) -> dict:
            # The decomposition gate. TEAMS-flavored sibling of plan_approver:
            # park a durable Inbox item, wait, and on approval create the items.
            items = _args.get("items") or []
            body = "\n".join(
                f"- {i.get('title', '?')} — Done when: {i.get('criteria', '?')}"
                for i in items
                if isinstance(i, dict)
            )
            item = manager.inbox.add_plan(
                session_id,
                "Approve the proposed work items?",
                body=body,
                inbox=_route(),
                visibility=_visibility(),
                tool_call_id=tool_call_id,
            )
            if item.state == "pending":
                manager.persist_session(session_id)
                await _mirror(item)
            resp = _parse_json(await manager.inbox.wait(item.id))
            if not resp.get("approved"):
                return {
                    "approved": False,
                    "feedback": resp.get("feedback") or "the user declined the split",
                }
            return manager.board_create_items(
                session_id, [i for i in items if isinstance(i, dict)]
            )

        async def _apply_model(model: Optional[str], *, echo: bool = True) -> None:
            # Mid-session rebind is allowed (roadmap item 3, supersedes the 2026-07-04
            # lock): history is canonical and providers convert per call. A real switch
            # appends a persisted notice; broadcast it so live views render the marker
            # and update their header. Never rebind mid-turn — the running loop reads
            # `engine.model` per iteration and a mixed turn is exactly the breakage the
            # old lock existed to prevent.
            if not model or manager.is_running(session_id):
                return
            if not manager.model_pick_allowed(model):
                # A company-gateway model that is no longer on this person's server list.
                # The composer sends its visible model with every message, so a client
                # whose state is one event behind would re-pin the id the server has just
                # moved this session away from — and the turn would go out on it. Refuse
                # the pick BEFORE it pins anything, and say what the session is really on
                # so the client corrects itself (same echo a real switch sends).
                await manager.broadcast_session(
                    session_id, {"type": "model_changed", "data": {"model": engine.model}}
                )
                return
            # An explicit pick from the composer: from here on a default-model change
            # in Settings leaves this draft alone (manager.set_default_model). Set BEFORE
            # the redundant-pick return below — deliberately re-picking the model you are
            # already on still pins it, exactly as it did before that return existed.
            engine.model_pinned = True
            # A pick the engine is already on is otherwise a no-op: api.ts re-sends
            # outstanding picks on every socket open (C6), so the redundant frame is the
            # NORMAL case on a reconnect. Return before switch_model so nothing is
            # broadcast and the client's own state is left alone (audit 2026-09-13).
            if engine.model == model:
                return
            notice = engine.switch_model(model)
            # Same rule as a mode change (owner ask 2026-09-02): picking a model is a
            # SETTING, not activity. `switch_model` speaks once the transcript holds any
            # non-system message, so a draft carrying only the Auto-approve banner used to
            # earn a Recents row here, stamped now — and boot would resume that ghost.
            _persist_bookkeeping()
            # ALWAYS echo (contract C3, audit 2026-09-13). `notice is None` means the
            # switch took but wrote no transcript marker — the draft case, which used to
            # return here without telling anyone. api.ts flushes a queued set_model at
            # socket open and the server reads it only AFTER sending "ready", so the
            # client's "ready" handler reverted the user's pick and, with no echo, nothing
            # ever corrected it. `text` present ⇒ append the notice; absent ⇒ chip only.
            if not echo and notice is None:
                # A user_message carries the composer's CURRENT selection on EVERY send
                # (api.ts, race-proofing from 2026-07-04), so a silent first bind there
                # is a re-assert, not a pick — echoing it would fire model_changed on the
                # first message of every session. A real mid-session switch still speaks.
                return
            data: dict[str, Any] = {"model": model}
            if notice is not None:
                data["text"] = notice
            await manager.broadcast_session(
                session_id, {"type": "model_changed", "data": data}
            )

        def _resolve_pending(resolution: str) -> None:
            # Live WS responses resolve THE session's single pending prompt (one at a time, since the
            # agent blocks). Reconnect / Inbox resolve by id via REST instead.
            pend = manager.inbox.pending(session_id)
            if pend and manager.inbox.resolve(pend[0].id, resolution):
                # Answered here, so any WeChat mirror of the same prompt is stale: cancel its
                # expiry watchdog and tell the phone it was handled on the computer.
                manager.cancel_weixin_watchdog(pend[0].id)
                manager.notify_prompt_resolved(pend[0], resolution, via="app")

        workspace = ws.query_params.get("workspace")
        raw_project_id = ws.query_params.get("project_id")
        project_id = raw_project_id if raw_project_id is not None else None
        # A feature worktree that no longer exists (archive cleanup, a hand delete) means
        # the repo root — never a "no valid workspace" close the client would retry forever.
        workspace = manager.resolve_missing_worktree(session_id, workspace)
        # An engine-build crash must never take the raw ASGI exit: the socket would just
        # drop and the GUI sit disconnected with a dead Send button and no hint why
        # (owner-hit 2026-08-30 — a GBK decode error in the git snapshot killed every
        # connect to one workspace). Tell the client, then close.
        async def fail_connect(message: str) -> None:
            # `fatal` tells the GUI this died BEFORE the session was live, so the notice
            # renders without a Retry button: the socket is already closed, and a retry
            # frame on a closed socket is silently dropped, leaving the view spinning.
            try:
                await ws.send_json(
                    {"type": "error", "data": {"error": message[:300], "fatal": True}}
                )
                await ws.close()
            except Exception:
                pass  # client already gone — nothing left to tell

        async def _prepare() -> tuple[Any, dict[str, Any]]:
            # The lock lives on the manager, not here: two sockets for one id can be in
            # flight at once (the GUI bumps connectNonce on a coworker/folder pick), and
            # so can a durable Inbox resume or an inbound DM for the same session — all
            # of which build engines. One lock per id covers every caller (audit
            # 2026-09-13); this sequence is NOT re-entrant, since retarget_draft drops the
            # cached engine and prepare_mcp_tools returns [] while one is cached.
            async with manager.engine_lock(session_id):
                t0 = time.monotonic()
                # A never-used draft reconnecting with another coworker/folder keeps its id
                # (owner ask 2026-09-02) — this drops its cached engine so the rebuild below
                # targets the new pick. It must run BEFORE prepare_mcp_tools, which returns []
                # while an engine is cached.
                manager.retarget_draft(
                    session_id, workspace=workspace, agent=agent, project_id=project_id
                )
                t1 = time.monotonic()
                mcp_tools = await manager.prepare_mcp_tools(
                    session_id, workspace=workspace, agent=agent
                )
                t2 = time.monotonic()
                # get_engine is synchronous and expensive — 100-250 ms of skill/prompt
                # assembly, and up to ~20 s when a git spawn stalls (environment.py runs
                # four commands at timeout=5). Run on the loop it froze EVERY other
                # session, every REST call and the model-catalog poll for that whole
                # window (owner's "several seconds" report, measured 2026-09-13), so it
                # goes to a worker thread. Safe there since C1 made the build thread-safe
                # and nothing on the path needs the running loop except the memory-toast
                # notifier, which degrades to a lost toast by design.
                engine = await asyncio.to_thread(
                    functools.partial(
                        manager.get_engine,
                        session_id,
                        workspace=workspace,
                        agent=agent,
                        project_id=project_id,
                        approver=approver,
                        extra_tools=mcp_tools,
                        directory_requester=directory_requester,
                        plan_approver=plan_approver,
                        question_asker=question_asker,
                        tool_requester=tool_requester,
                        team_approver=team_approver,
                        items_approver=items_approver,
                    )
                )
                t3 = time.monotonic()
                _log_connect_timing(session_id, t0, t1, t2, t3)
                if engine is None:
                    # The fail_connect transport (tell the client, then close) is the one
                    # this path has always used; the raise below routes it through the
                    # shared handler at the bottom of the block.
                    raise _ConnectFailure(
                        "no valid workspace — choose a project folder first"
                    )
            # MCP servers that failed to start while preparing this session's tools:
            # leave a quiet, persistent notice instead of the session silently lacking
            # them (drill 2026-08-20: three silent startup failures in a row).
            for name, err in manager.pop_mcp_failures(session_id):
                detail = f": {err}" if err else ""
                # `server` makes the notice structured: the GUI renders one quiet line
                # with the full error behind a disclosure + an Open-Connectors action
                # (owner ruling 2026-08-21) instead of a wall of stderr.
                engine._append_notice(
                    "mcp_error",
                    f"MCP server “{name}” failed to start{detail}"[:500],
                    server=name,
                )
            # Auto-compaction failure prompt (OPE-27): only an ATTENDED session may be asked
            # Retry/Trim — unattended runs auto-trim (the policy in engine._compact_now).
            engine.is_attended = lambda: _visibility() == VIS_INLINE
            # Built inside the guard: workspace_command_trust reads the workspace's
            # .coworker/config.toml, so a malformed one must not escape either.
            ready_data = {
                "session_id": session_id,
                # A reconnect can land MID-TURN (sidebar revisit, app relaunch, WS
                # drop). Without server truth the GUI never learns a turn is live —
                # no Stop button, no waiting row (owner catch 2026-08-24).
                "running": manager.is_running(session_id),
                "agent": getattr(engine, "agent_name", "code"),
                "model": engine.model,
                "mode": engine.permissions.mode.value,
                "workspace": (
                    str(getattr(engine, "executor").cwd)
                    if getattr(engine, "executor", None)
                    else None
                ),
                # UX-029: the GUI never shows a temporary folder's raw path — this flag
                # is how it knows to say "Temporary folder" (and offer Save as project).
                "temp_workspace": manager.is_temp_workspace(
                    str(getattr(engine, "executor").cwd)
                    if getattr(engine, "executor", None)
                    else None
                ),
                "command_trust": manager.workspace_command_trust(
                    str(getattr(engine, "audit_context", {}).get("workspace", ""))
                ),
                # Context panel: occupancy on reconnect, so a reopened session shows its
                # meter before any new turn runs.
                "context": engine._safe_context_snapshot(),
                    # The branch the shell is on (a reopened session has no folder pick
                    # to learn it from) and the feature worktree, if start_worktree made one.
                    "branch": manager.session_branch(session_id),
                    "worktree": manager.session_worktree(session_id),
                    "project_id": getattr(engine, "_project_id", None),
            }
            return engine, ready_data

        try:
            # Capped (2026-10-26, see the constant near its top): a hung MCP handshake used
            # to park the socket in an open-but-unready limbo — the GUI sat looking idle and
            # frozen over a still-streaming turn (owner report, session 432e97a2-22b).
            # A timeout cancels _prepare at its next await; the abandoned to_thread build
            # still lands in the manager cache, so the next connect (the GUI now
            # auto-reconnects) reuses it instead of starting over.
            engine, ready_data = await asyncio.wait_for(
                _prepare(), _CONNECT_PREPARE_TIMEOUT_SECONDS
            )
        except _ConnectFailure as exc:
            await fail_connect(str(exc))
            return
        except asyncio.TimeoutError:
            logger.warning(
                "connect preparation timed out after %ss for session %s",
                int(_CONNECT_PREPARE_TIMEOUT_SECONDS),
                session_id,
            )
            await fail_connect(
                f"this session took more than {int(_CONNECT_PREPARE_TIMEOUT_SECONDS)}s "
                "to prepare (an MCP server or engine startup is hanging) — the app "
                "will reconnect automatically"
            )
            return
        except Exception as exc:
            logger.exception("session connect failed for session %s", session_id)
            await fail_connect(f"could not start this session: {exc}")
            return
        await ws.send_json({"type": "ready", "data": ready_data})

        def _persist_bookkeeping() -> None:
            # A mode banner/marker on a session with a user turn is persisted in place
            # (touch=False: bookkeeping never reorders Recents). On a DRAFT it is a
            # setting, not activity: keep it in the cached engine and let the first turn's
            # checkpoint write the row — unless an early record already exists (a shared
            # folder wrote one), which is updated in place.
            if (
                not SessionManager.is_draft(engine.messages)
                or manager.session_store.load(session_id) is not None
            ):
                manager.save(session_id, engine, touch=False)

        # Checkpoint events: persist mid-turn so a crash/quit can't eat the conversation.
        # turn_start = the user message just landed (a brand-new session gets its row here,
        # not at connect — empty never-used sessions shouldn't appear in Recents);
        # permission_required/directory_requested = parked indefinitely on the user;
        # iteration_end = a model response + its tool results completed.
        _CHECKPOINTS = {
            "turn_start",
            "permission_required",
            "directory_requested",
            "plan_proposed",
            "iteration_end",
        }

        async def run_turn(
            content, *, retry: bool = False, display=None, preflight=None
        ) -> None:
            # The receive loop atomically claims this session before scheduling the task.
            # Keeping the claim outside prevents two back-to-back frames from both starting.
            try:
                # Uploaded PDF originals are copied into the conversation's scratch folder
                # (a path note rides next to each PDF part) so local tools and MCP servers
                # can work on the exact bytes, not only the model-facing rendition.
                if not retry and isinstance(content, list) and any(
                    isinstance(part, dict) and part.get("type") == "file"
                    for part in content
                ):
                    try:
                        content = await asyncio.to_thread(
                            materialize_pdf_attachments,
                            content,
                            manager._provision_scratch(session_id),
                        )
                    except (OSError, ValueError, RuntimeError):
                        # The detail goes to the log only: an OSError names the file path.
                        logger.exception(
                            "could not copy PDF attachments for session %s", session_id
                        )
                        await manager.broadcast_session(
                            session_id,
                            {
                                "type": "input_rejected",
                                "data": {"error": "无法保存 PDF 附件，详见应用日志"},
                            },
                        )
                        return
                events = (
                    engine.retry(trigger="user")
                    if retry
                    else engine.run(content, display=display, preflight=preflight, trigger="user")
                )
                async for event in events:
                    # Broadcast to every socket viewing this session (this socket included — it's a
                    # registered client), so a second view of the same session stays in sync too.
                    await manager.broadcast_session(
                        session_id, {"type": event.type.value, "data": event.data}
                    )
                    if event.type.value in _CHECKPOINTS:
                        manager.save(session_id, engine)
                    if event.type.value == "turn_start":
                        # Title on the user's words the moment they land — never behind
                        # a long agentic turn (owner catch 2026-08-24). Contained like
                        # the same call inside `mark_idle`: naming a session is cosmetic
                        # and must not take the turn down. Unguarded, a failing auto-title
                        # ends the turn with no answer, and the `except` below then reports
                        # it to the user as a failed turn.
                        try:
                            manager._maybe_autotitle(session_id)
                        except Exception:
                            logger.exception(
                                "auto-title failed for session %s", session_id
                            )
            except asyncio.CancelledError:
                # A cancel is not a failure of the turn: report nothing, let the
                # `finally` below free the session and send `turn_done`, and re-raise so
                # the Task ends up cancelled rather than "succeeded". `CancelledError` is
                # a BaseException, so the clause below would miss it anyway; this one
                # keeps it that way if that clause is ever widened.
                raise
            except Exception as exc:
                # Nothing downstream handles this. `claim_turn` hands the coroutine to
                # `manager.spawn_turn_task` -> `spawn_retained`, whose done callback only
                # discards the Task (it never reads `.exception()`), and nothing awaits
                # the Task. Before this clause, a raise out of the turn (e.g. a checkpoint
                # `save` that raises, or an exception the engine does not catch itself)
                # left a single ERROR-level record: asyncio's own "Task exception was
                # never retrieved", which carries the full traceback and names
                # `run_turn()` but sits on the `asyncio` logger with no session id. The
                # client saw no failure at all: after `turn_start` it got only the
                # `turn_done` from the `finally`. The background-turn path
                # (`deliver_to_session`) already catches here too.
                # Logged first: the client only ever gets the class name, so this is the
                # one place the traceback is kept, and it must not wait on a report that
                # may itself fail.
                logger.exception("turn failed for session %s", session_id)
                # One sentence for both the live frame and the persisted notice, so the
                # two carry the same text. Only the exception's CLASS: `str(exc)` can
                # carry an absolute path (an OSError names its file) or a secret; the
                # detail belongs in the log.
                notice = (
                    f"the turn stopped unexpectedly ({type(exc).__name__}); "
                    "see the app log for details"
                )
                try:
                    # Recorded in the transcript, not only broadcast. Opening a session
                    # rebuilds it from `/v1/sessions/{id}/messages` (the cached engine's
                    # messages while it lives, the stored record after), and a notice item
                    # only ever comes from a `role == "notice"` message there
                    # (itemsFromMessages.ts); with a broadcast alone, nothing in those
                    # messages recorded the failure. This appends to `engine.messages`;
                    # the `finally`'s save below writes it to disk.
                    # No double display: `_append_notice` broadcasts nothing, and the GUI
                    # only REPLACES its items with that rebuild, when it opens a session
                    # (App.tsx) — it never merges the two.
                    # `kind="error"` also makes the tail retriable
                    # (`engine._tail_is_retriable_error`), so the Retry this notice offers
                    # re-runs the turn; without it, a retry frame only gets `turn_done` back.
                    # Contained on its own: if the failure was a save, the `finally`'s save
                    # may fail too, and losing the stored copy must not also cost the live
                    # report below.
                    engine._append_notice("error", notice)
                except Exception:
                    logger.exception(
                        "could not persist the turn failure for session %s", session_id
                    )
                try:
                    # Sent before the `turn_done` below, which is where the GUI ends the
                    # turn (App.tsx: `setRunning(false)`), so the failure arrives while the
                    # turn is still open. No `fatal` flag: `fatal` marks a session that
                    # died before it went live (see `fail_connect`); this one is alive.
                    await manager.broadcast_session(
                        session_id, {"type": "error", "data": {"error": notice}}
                    )
                except Exception:
                    logger.exception(
                        "could not report the turn failure for session %s", session_id
                    )
            finally:
                # Post-turn bookkeeping must not change the outcome of a turn that
                # already ran. A raise here would reach nobody either, and one before the
                # last step would skip the `turn_done` broadcast, leaving the GUI without
                # its end-of-turn signal. Each step is contained separately, as in the
                # `finally` of `SessionManager.deliver_to_session`. `mark_idle` frees the
                # session in its first statement, so containing a failure after that
                # cannot leave the session marked as running.
                try:
                    manager.mark_idle(session_id)
                except Exception:
                    logger.exception(
                        "post-turn bookkeeping failed for session %s", session_id
                    )
                try:
                    manager.save(session_id, engine)
                except Exception:
                    logger.exception(
                        "post-turn save failed for session %s", session_id
                    )
                try:
                    await manager.broadcast_session(
                        session_id, {"type": "turn_done", "data": {}}
                    )
                except Exception:
                    logger.exception(
                        "turn_done broadcast failed for session %s", session_id
                    )

        # This socket is now a live view of the session; background turns (channel delivery,
        # self-wake, durable resume) broadcast here too, not just locally driven run_turns.
        manager.register_session_client(session_id, ws.send_json)
        if engine.permissions.mode is Mode.AUTO_APPROVE and not any(
            m.get("kind") == "mode_notice" for m in engine.messages
        ):
            from coworker.permissions import AUTO_APPROVE_NOTICE

            engine._append_notice(
                "mode_notice", AUTO_APPROVE_NOTICE, title="Auto-approve is on."
            )
            _persist_bookkeeping()  # migration ≠ activity, and a draft keeps no row
            await ws.send_json(
                {
                    "type": "mode_notice",
                    "data": {
                        "title": "Auto-approve is on.",
                        "text": AUTO_APPROVE_NOTICE,
                    },
                }
            )
        inbound_times: deque[float] = deque()

        async def reject_input(reason: str, *, cause: str | None = None) -> None:
            # Input validation failures are not provider failures and must not offer "Retry"
            # or flush an in-progress assistant stream in the GUI. `cause` is a stable,
            # machine-readable tag the GUI keys behaviour off (e.g. "busy" → keep the draft
            # and lock the composer until the running turn ends); the human `error` text is
            # localized/displayed and must never carry it.
            data: dict[str, Any] = {"error": reason}
            if cause:
                data["reason"] = cause
            await ws.send_json({"type": "input_rejected", "data": data})

        async def claim_turn(
            *, retry: bool = False, content=None, display=None, preflight=None
        ) -> None:
            if not manager.try_mark_running(session_id):
                # `reason="busy"`: the session is already running a turn. The GUI treats
                # this one specially — it re-marks itself running (showing Stop, locking
                # the composer) and keeps the typed draft, rather than leaving the input
                # falsely idle for the user to resend into another rejection.
                await reject_input(
                    "This session is already running a turn. Wait for it to finish or stop it.",
                    cause="busy",
                )
                return
            manager.spawn_turn_task(
                run_turn(content, retry=retry, display=display, preflight=preflight)
            )

        try:
            while True:
                try:
                    message = await ws.receive_json()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    await reject_input("Invalid WebSocket message: expected JSON.")
                    continue

                now = asyncio.get_running_loop().time()
                while (
                    inbound_times
                    and now - inbound_times[0] > _WS_RATE_LIMIT_WINDOW_SECONDS
                ):
                    inbound_times.popleft()
                if len(inbound_times) >= _WS_RATE_LIMIT_COUNT:
                    await reject_input("Too many WebSocket messages; reconnect and try again.")
                    await ws.close(code=1008)
                    return
                inbound_times.append(now)

                if not isinstance(message, dict):
                    await reject_input("Invalid WebSocket message: expected an object.")
                    continue
                kind = message.get("type")
                if not isinstance(kind, str):
                    await reject_input("Invalid WebSocket message: missing string type.")
                    continue
                if kind == "approval":
                    _resolve_pending(message.get("decision", "deny"))
                elif kind == "directory_response":
                    _resolve_pending(
                        json.dumps(
                            {
                                "granted": bool(message.get("granted")),
                                "path": message.get("path", ""),
                                "writable": bool(message.get("writable", False)),
                            }
                        )
                    )
                elif kind == "tool_response":
                    _resolve_pending(
                        json.dumps({"approved": bool(message.get("approved"))})
                    )
                elif kind == "plan_response":
                    _resolve_pending(
                        json.dumps(
                            {
                                "approved": bool(message.get("approved")),
                                "mode": message.get("mode", "interactive"),
                                "feedback": message.get("feedback", ""),
                            }
                        )
                    )
                elif kind in ("team_response", "items_response"):
                    _resolve_pending(
                        json.dumps(
                            {
                                "approved": bool(message.get("approved")),
                                "feedback": message.get("feedback", ""),
                                **(
                                    {"enable_chat": bool(message.get("enable_chat"))}
                                    if "enable_chat" in message
                                    else {}
                                ),
                            }
                        )
                    )
                elif kind == "question_response":
                    _resolve_pending(str(message.get("answer", "")))
                elif kind == "allow_anyway":
                    # §8.4: the user clicked "Allow anyway" on a reviewer-denied tool card.
                    # Registers a ONE-SHOT exact-action approval on the engine; the GUI then
                    # sends its canned retry message through the normal user_message path,
                    # and the re-proposed identical action runs without the reviewer/card.
                    name = message.get("name")
                    arguments = message.get("arguments")
                    if not isinstance(name, str) or not name:
                        await reject_input("Invalid allow_anyway: missing tool name.")
                    elif arguments is not None and not isinstance(arguments, dict):
                        await reject_input("Invalid allow_anyway: arguments must be an object.")
                    else:
                        engine.approve_action_once(name, arguments or {})
                elif kind == "interrupt":
                    engine.request_interrupt()
                elif kind == "retry":
                    # Re-run after a provider error (engine guards on the error-notice
                    # tail, so a stray frame is a no-op that still ends with turn_done).
                    await claim_turn(retry=True)
                elif kind == "set_mode":
                    try:
                        new_mode = Mode(message.get("mode"))
                    except (TypeError, ValueError):
                        pass
                    else:
                        previous = engine.permissions.mode
                        engine.permissions.mode = new_mode
                        if new_mode is Mode.PLAN:
                            # propose_plan is held back at build time (prompt-budget
                            # cut) unless the session STARTED in plan mode; a mid-
                            # session flip into plan mode needs it ready for the very
                            # next turn's schema, not left to a blind first call.
                            # None for a lead session, which never registers it.
                            engine.registry.get("propose_plan")
                        if previous is not new_mode:
                            manager.audit_autonomy_change(
                                session_id, "mode", previous.value, new_mode.value
                            )
                            # The transcript records which mode each exchange ran under
                            # (owner ruling 2026-08-24): full explainer the first time a
                            # session enters Auto-Approve, a one-line marker otherwise.
                            # Server-authored + persisted, so reloads show it in place
                            # exactly once instead of re-announcing on every restart.
                            from coworker.permissions import (
                                AUTO_APPROVE_NOTICE,
                                MODE_LABELS,
                            )

                            if new_mode is Mode.AUTO_APPROVE and not any(
                                m.get("kind") == "mode_notice"
                                for m in engine.messages
                            ):
                                engine._append_notice(
                                    "mode_notice",
                                    AUTO_APPROVE_NOTICE,
                                    title="Auto-approve is on.",
                                )
                                notice_data = {
                                    "title": "Auto-approve is on.",
                                    "text": AUTO_APPROVE_NOTICE,
                                }
                            elif SessionManager.is_draft(engine.messages):
                                # A draft's mode is a setting, not history (owner ask
                                # 2026-09-02): no marker in the transcript, no row.
                                notice_data = None
                            else:
                                label = MODE_LABELS.get(
                                    new_mode.value, new_mode.value
                                )
                                engine._append_notice(
                                    "mode_switch", f"{label} is on."
                                )
                                notice_data = {"text": f"{label} is on."}
                            # A mode switch with no accompanying message is bookkeeping,
                            # not activity (owner ruling 2026-08-24): the transcript
                            # records it, Recents doesn't reorder. The next real turn's
                            # checkpoint save bumps recency as usual.
                            _persist_bookkeeping()
                            if notice_data is not None:
                                await manager.broadcast_session(
                                    session_id,
                                    {"type": "mode_notice", "data": notice_data},
                                )
                            # Chip-only echo of the accepted mode (contract C3, audit
                            # 2026-09-13). mode_notice is the TRANSCRIPT channel and a
                            # draft deliberately has none, so the client had no way to
                            # learn its pick landed — and "ready", which arrives after
                            # the flushed set_mode was queued, reverted it. Sent on every
                            # accepted change, draft or not; the canonical Mode value, so
                            # a client that sent the legacy "auto" gets back
                            # "bypass-approvals" (contract C4).
                            await manager.broadcast_session(
                                session_id,
                                {
                                    "type": "mode_changed",
                                    "data": {"mode": engine.permissions.mode.value},
                                },
                            )
                elif kind == "set_model":
                    model = message.get("model")
                    if model is not None and not isinstance(model, str):
                        await reject_input("Invalid model: expected a string.")
                    else:
                        await _apply_model(model)
                elif kind == "user_message":
                    raw_text = message.get("text")
                    if raw_text is None:
                        raw_text = ""
                    if not isinstance(raw_text, str):
                        await reject_input("Invalid message text: expected a string.")
                        continue
                    text = raw_text.strip()
                    raw_attachments = message.get("attachments")
                    attachments = [] if raw_attachments is None else raw_attachments
                    # Reject an oversized frame instead of buffering it into a turn. Send a
                    # visible error so the surface can tell the user, and drop the message.
                    if not isinstance(attachments, list):
                        await reject_input("Invalid attachments: expected a list.")
                        continue
                    reject = None
                    if len(text) > _MAX_MESSAGE_TEXT_CHARS:
                        reject = (
                            f"Message too long ({len(text)} chars; "
                            f"limit {_MAX_MESSAGE_TEXT_CHARS})."
                        )
                    elif len(attachments) > _MAX_ATTACHMENTS:
                        reject = (
                            f"Too many attachments ({len(attachments)}; "
                            f"limit {_MAX_ATTACHMENTS})."
                        )
                    elif any(not isinstance(a, dict) for a in attachments):
                        reject = "Invalid attachment: expected an object."
                    elif _json_value_size(attachments) > _MAX_ATTACHMENTS_BYTES:
                        reject = "Attachments too large (limit 15 MB per message)."
                    else:
                        for attachment in attachments:
                            attachment_kind = attachment.get("kind")
                            name = attachment.get("name")
                            mime = attachment.get("mime")
                            if attachment_kind not in {"image", "pdf", "text"}:
                                reject = "Invalid attachment kind."
                            elif name is not None and (
                                not isinstance(name, str) or len(name) > 1024
                            ):
                                reject = "Invalid attachment name."
                            elif mime is not None and (
                                not isinstance(mime, str) or len(mime) > 255
                            ):
                                reject = "Invalid attachment MIME type."
                            elif attachment_kind == "image":
                                data = attachment.get("data_url")
                                if (
                                    not isinstance(data, str)
                                    or not data.startswith("data:image/")
                                    or ";base64," not in data
                                    or len(data) > MAX_IMAGE_CHARS
                                ):
                                    reject = "Invalid or oversized image attachment."
                            elif attachment_kind == "pdf":
                                data = attachment.get("data_url")
                                if (
                                    not isinstance(data, str)
                                    or not data.startswith(
                                        "data:application/pdf;base64,"
                                    )
                                    or len(data) > MAX_PDF_CHARS
                                ):
                                    reject = "Invalid or oversized PDF attachment."
                            else:
                                body = attachment.get("text")
                                if (
                                    not isinstance(body, str)
                                    or len(body) > MAX_TEXT_CHARS
                                ):
                                    reject = "Invalid or oversized text attachment."
                            if reject is not None:
                                break
                    if reject is not None:
                        await reject_input(reject)
                        continue
                    # The composer sends its visible model with every message — the FIRST
                    # one binds the session (race-proof across reconnects; see api.ts
                    # Session.userMessage), later ones may switch it (notice persisted).
                    model = message.get("model")
                    if model is not None and not isinstance(model, str):
                        await reject_input("Invalid model: expected a string.")
                        continue
                    # Force-run (SKILLS-SPEC §4.1 #3): the composer's `/skill` pick rides as a
                    # separate field. Validated against the session's effective menu — a muted
                    # or unknown skill is a visible error, never a silent no-op (§4.6 #15).
                    # The model-facing framing goes into `content`; the transcript shows the
                    # user's literal "/name …" line via the `_display` sidecar (one bubble).
                    skill = message.get("skill")
                    display = None
                    if skill is not None:
                        if not isinstance(skill, str) or not skill.strip():
                            await reject_input("Invalid skill: expected a name.")
                            continue
                        skill = skill.strip()
                        menu = manager.effective_skill_names(session_id, workspace)
                        if skill not in menu:
                            await reject_input(
                                f"Skill '{skill}' is not available in this session."
                            )
                            continue
                        # The user asked for it by name: a manual-only skill (来源与升级
                        # §3) becomes loadable in this session from here on.
                        manager.note_skill_invoked(session_id, skill)
                        display = f"/{skill}" + (f" {text}" if text else "")
                        text = (
                            f'Use the skill "{skill}" for this request: first call '
                            f'load_skill("{skill}") and follow its instructions.'
                            + (f"\n\n{text}" if text else "")
                        )
                    # 开工前核对 (coworker/guidance.py): the composer's 核对 button sends
                    # `preflight: true` to force the check on this turn; absent → the
                    # engine's automatic gate (first task message of the session).
                    preflight = message.get("preflight")
                    if preflight is not None and not isinstance(preflight, bool):
                        await reject_input("Invalid preflight: expected a boolean.")
                        continue
                    await _apply_model(model, echo=False)
                    if text or attachments:
                        content = build_user_content(text, attachments)
                        await claim_turn(
                            content=content, display=display, preflight=preflight
                        )
                else:
                    await reject_input(f"Unknown WebSocket message type: {kind}.")
        except WebSocketDisconnect:
            pass
        finally:
            manager.unregister_session_client(session_id, ws.send_json)

    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket) -> None:
        """App-wide event stream (session-independent): the GUI keeps one open for
        pushes like automation_run_started (the UX-026 toast). Read-only — inbound
        frames are ignored; the receive loop just detects disconnect."""
        if not _websocket_authenticated(ws):
            await ws.close(code=1008)
            return
        if not _origin_allowed(ws.headers.get("origin")):
            await ws.close(code=1008)
            return
        await ws.accept(subprotocol="openworker" if api_token else None)
        manager.register_event_client(ws.send_json)
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            manager.unregister_event_client(ws.send_json)

    return app


def _parse_json(s: str) -> dict[str, Any]:
    """Parse a structured Inbox resolution (directory/plan carry their reply as a JSON string)."""
    try:
        v = json.loads(s) if s else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _openai_response(model: str, turn: AssistantTurn) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": turn.text or ""}
    if turn.tool_calls:
        message["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
            }
            for tc in turn.tool_calls
        ]
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:12],
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": turn.finish_reason or "stop",
            }
        ],
    }
