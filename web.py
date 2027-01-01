"""
Web Status Dashboard & Health Server for Dorm Inspector Bot.
FastAPI-based single-page application and REST API showing real-time bot status,
active dorms, cleaning duties, inspection photo approvals, token leaderboards, and fines.
"""

import asyncio
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
import uvicorn

import config
import db
from scheduler import get_dorm_week_info, get_effective_cleaners

logger = logging.getLogger("DormInspectorWeb")

START_TIME = time.time()

_sse_lock = threading.Lock()
_dorm_sse_subscribers: Dict[int, Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

def _broadcast_dorm_update(dorm_id: int) -> None:
    """Thread-safe wake-up for all active SSE subscribers watching dorm_id."""
    with _sse_lock:
        targets = list(_dorm_sse_subscribers.get(dorm_id, ()))
    for loop, queue in targets:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, "updated")
        except Exception:
            pass

db.register_dorm_change_listener(_broadcast_dorm_update)

app = FastAPI(
    title="Dorm Inspector Bot Status Dashboard",
    description="Real-time multi-tenant monitoring dashboard for Dorm Inspector Bot",
    version="2.0.0",
    docs_url=None,
    redoc_url=None
)

@app.middleware("http")
async def prevent_stale_dashboard_cache(request: Request, call_next):
    """Ensure API endpoints and dashboard HTML are never cached by browsers or proxies."""
    response = await call_next(request)
    if request.url.path.startswith("/api/") or request.url.path in ("/", "/dashboard", "/status", "/bot-status", "/admin"):
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
    return response

AUTH_COOKIE_NAME = "dorm_dashboard_session"
ADMIN_AUTH_COOKIE_NAME = "dorm_admin_session"
TELEGRAM_LOGIN_MAX_AGE_SECONDS = 300
DASHBOARD_SESSION_SECONDS = 8 * 60 * 60

class DashboardApprovalRequest(BaseModel):
    week_start: str
    rating: int = Field(default=5, ge=1, le=5)
    review_text: Optional[str] = Field(default=None, max_length=500)

class AdminKeyLoginRequest(BaseModel):
    access_key: str = Field(min_length=1, max_length=256)

def _session_signing_key() -> bytes:
    if not config.BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram authentication is not configured.")
    return hashlib.sha256(config.BOT_TOKEN.encode("utf-8") + b":dashboard-session").digest()

def _create_dashboard_session(user_id: int, expires_at: int) -> str:
    payload = base64.urlsafe_b64encode(f"{user_id}:{expires_at}".encode("ascii")).decode("ascii").rstrip("=")
    signature = hmac.new(_session_signing_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"

def _dashboard_session_user_id(request: Request) -> Optional[int]:
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    expected = hmac.new(_session_signing_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        padded = payload + "=" * (-len(payload) % 4)
        user_text, expiry_text = base64.urlsafe_b64decode(padded).decode("ascii").split(":", 1)
        user_id, expiry = int(user_text), int(expiry_text)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if expiry <= int(time.time()):
        return None
    return user_id

def _require_dashboard_user(request: Request) -> int:
    user_id = _dashboard_session_user_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Sign in with Telegram to continue.")
    return user_id

async def _require_dorm_member(request: Request, dorm: Dict[str, Any]) -> int:
    user_id = _require_dashboard_user(request)
    member = await db.get_dorm_member(dorm["dorm_id"], user_id)
    if not member and user_id != dorm.get("admin_id") and user_id != getattr(config, "ADMIN_ID", 0):
        raise HTTPException(status_code=403, detail="Only members of this dorm can access this information.")
    return user_id

def _configured_platform_admin_id() -> int:
    try:
        return int(getattr(config, "ADMIN_ID", 0) or 0)
    except (TypeError, ValueError):
        return 0

def _configured_web_admin_key() -> str:
    return str(getattr(config, "WEB_ADMIN_KEY", "") or "").strip()

def _admin_access_key_and_source() -> tuple[str, str]:
    """Return (secret, source) for admin key auth without ever exposing the secret."""
    dedicated_key = _configured_web_admin_key()
    if dedicated_key:
        return dedicated_key, "web_admin_key"
    bot_token = str(getattr(config, "BOT_TOKEN", "") or "").strip()
    if bot_token:
        return bot_token, "bot_token"
    return "", "none"

def _admin_signing_key() -> Optional[bytes]:
    key, _ = _admin_access_key_and_source()
    if not key:
        return None
    return hashlib.sha256(key.encode("utf-8") + b":platform-admin-session").digest()

def _create_admin_key_session(expires_at: int) -> str:
    signing_key = _admin_signing_key()
    if not signing_key:
        raise HTTPException(status_code=503, detail="Admin access key login is not enabled.")
    payload = base64.urlsafe_b64encode(f"admin:{expires_at}".encode("ascii")).decode("ascii").rstrip("=")
    signature = hmac.new(signing_key, payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"

def _has_valid_admin_key_session(request: Request) -> bool:
    signing_key = _admin_signing_key()
    if not signing_key:
        return False
    token = request.cookies.get(ADMIN_AUTH_COOKIE_NAME)
    if not token or "." not in token:
        return False
    payload, signature = token.rsplit(".", 1)
    expected = hmac.new(signing_key, payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return False
    try:
        padded = payload + "=" * (-len(payload) % 4)
        role, expiry_text = base64.urlsafe_b64decode(padded).decode("ascii").split(":", 1)
        expiry = int(expiry_text)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return False
    return role == "admin" and expiry > int(time.time())

def _get_platform_admin_context(request: Request) -> Dict[str, Any]:
    if _has_valid_admin_key_session(request):
        return {
            "authenticated": True,
            "is_admin": True,
            "user_id": None,
            "auth_method": "admin_key",
        }
    user_id = _dashboard_session_user_id(request)
    if user_id is not None:
        admin_id = _configured_platform_admin_id()
        return {
            "authenticated": True,
            "is_admin": bool(admin_id > 0 and user_id == admin_id),
            "user_id": user_id,
            "auth_method": "telegram",
        }
    return {
        "authenticated": False,
        "is_admin": False,
        "user_id": None,
        "auth_method": None,
    }

def _require_platform_admin(request: Request) -> Dict[str, Any]:
    ctx = _get_platform_admin_context(request)
    if not ctx["authenticated"]:
        raise HTTPException(status_code=401, detail="Admin authentication required.")
    if not ctx["is_admin"]:
        raise HTTPException(status_code=403, detail="Only the bot platform admin can access this page.")
    return ctx

def _is_https_request(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"

def _check_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        raise HTTPException(status_code=403, detail="A same-origin browser request is required.")
    origin_host = urlsplit(origin).netloc.casefold()
    request_host = request.headers.get("host", "").casefold()
    if not origin_host or origin_host != request_host:
        raise HTTPException(status_code=403, detail="Cross-origin dashboard actions are not allowed.")

def _verify_telegram_login(payload: Dict[str, Any]) -> Optional[int]:
    if not config.BOT_TOKEN:
        return None
    supplied_hash = payload.get("hash")
    try:
        auth_date = int(payload.get("auth_date", 0))
        user_id = int(payload.get("id", 0))
    except (TypeError, ValueError):
        return None
    now = int(time.time())
    if not supplied_hash or user_id <= 0 or auth_date > now + 30:
        return None
    if now - auth_date > TELEGRAM_LOGIN_MAX_AGE_SECONDS:
        return None

    check_lines = []
    for key in sorted(payload):
        if key == "hash":
            continue
        value = payload[key]
        if not isinstance(value, (str, int, float)):
            return None
        check_lines.append(f"{key}={value}")
    check_string = "\n".join(check_lines)
    secret_key = hashlib.sha256(config.BOT_TOKEN.encode("utf-8")).digest()
    expected_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(str(supplied_hash), expected_hash):
        return None
    return user_id

async def _get_review_context(
    dorm_code: str,
    week_start: Optional[str],
    user_id: int,
) -> tuple[Dict[str, Any], Any, Dict[str, Any]]:
    dorm = await db.get_dorm_by_code(dorm_code)
    if not dorm:
        raise HTTPException(status_code=404, detail="Dorm not found.")
    member = await db.get_dorm_member(dorm["dorm_id"], user_id)
    if not member:
        raise HTTPException(status_code=403, detail="Only members of this dorm can review this photo.")
    pairs = await db.get_dorm_pairs(dorm["dorm_id"])
    members = await db.get_dorm_members(dorm["dorm_id"])
    members_by_id = {member["user_id"]: member["name"] for member in members}
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)
    if not week_info or (week_start and week_info.week_start != week_start):
        raise HTTPException(status_code=409, detail="This review is not for the current cleaning week.")
    week_record = await db.get_week(week_info.week_start, dorm_id=dorm["dorm_id"])
    if not week_record:
        raise HTTPException(status_code=404, detail="Cleaning week not found.")
    approver_id = week_record.get("approver_id")
    if approver_id:
        is_authorized = (user_id == approver_id)
    else:
        cleaner_ids = {
            cid for cid in (
                week_record.get("cleaner1_id"),
                week_record.get("cleaner2_id"),
                week_record.get("cleaner3_id"),
            ) if cid
        }
        is_authorized = (
            user_id not in cleaner_ids
            and user_id in (dorm.get("admin_id"), getattr(config, "ADMIN_ID", 0))
        )
    if not is_authorized:
        raise HTTPException(status_code=403, detail="Only the assigned approver can review this photo.")
    return dorm, week_info, week_record

@app.on_event("startup")
async def on_startup() -> None:
    """Initialize database and seed default dorm if needed on server start."""
    try:
        await db.init_db()
        if getattr(config, "GROUP_ID", 0):
            await db.seed_default_dorm()
    except Exception as exc:
        logger.warning("Deferred web startup DB initialization (%s); bot startup will retry.", exc)

def get_uptime_seconds() -> int:
    return int(time.time() - START_TIME)

def _dorm_dashboard_code(dorm: Dict[str, Any]) -> str:
    code = dorm.get("dorm_code")
    if not code:
        raise HTTPException(status_code=500, detail="Dorm is missing its unique dashboard code.")
    return str(code)

def format_uptime(seconds: int) -> str:
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)

# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------
@app.get("/health", response_class=JSONResponse)
@app.get("/api/health", response_class=JSONResponse)
async def health_check() -> Dict[str, Any]:
    """Lightweight health probe endpoint for Docker / cloud orchestrators."""
    return {
        "status": "healthy",
        "service": "dorm-inspector-bot",
        "uptime": format_uptime(get_uptime_seconds()),
        "uptime_seconds": get_uptime_seconds(),
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

@app.get("/api/bot-status", response_class=JSONResponse)
async def get_public_bot_status() -> Dict[str, Any]:
    """Simple public bot telemetry with strictly non-private aggregate counts."""
    from services.ai_service import get_available_ai_providers

    stats = await db.get_public_bot_stats()
    server_ai_set = len(get_available_ai_providers(allow_env_fallback=True)) > 0
    dorm_ai_count = stats["dorms_with_ai"]
    ai_configured = server_ai_set or dorm_ai_count > 0

    return {
        "status": "online",
        "service": "Dorm Inspector Bot",
        "version": "2.0.0",
        "uptime": format_uptime(get_uptime_seconds()),
        "uptime_seconds": get_uptime_seconds(),
        "current_date": config.get_current_date().strftime("%A, %b %d, %Y"),
        "timezone": str(config.TIMEZONE),
        "database": {
            "engine": "PostgreSQL" if db.is_postgres() else "SQLite",
            "status": "connected"
        },
        "ai": {
            "configured": ai_configured,
            "server_ai_set": server_ai_set,
            "dorm_ai_count": dorm_ai_count
        },
        "counts": {
            "registered_dorms": stats["registered_dorms"],
            "active_dorms": stats["active_dorms"],
            "setup_dorms": stats["setup_dorms"],
            "members": stats["total_members"],
            "connected_members": stats["connected_members"]
        }
    }

@app.get("/api/admin/session", response_class=JSONResponse)
async def get_admin_session_state(request: Request) -> Dict[str, Any]:
    """Return current platform admin authentication status without exposing secrets or data."""
    ctx = _get_platform_admin_context(request)
    admin_id = _configured_platform_admin_id()
    telegram_enabled = bool(getattr(config, "BOT_USERNAME", "") and getattr(config, "BOT_TOKEN", "") and admin_id > 0)
    secret, source = _admin_access_key_and_source()
    return {
        **ctx,
        "telegram_login_enabled": telegram_enabled,
        "admin_key_enabled": bool(secret),
        "admin_key_source": source,
        "admin_id_configured": admin_id > 0,
    }

@app.post("/api/admin/login", response_class=JSONResponse)
async def admin_key_login(request: Request, payload: AdminKeyLoginRequest) -> JSONResponse:
    """Authenticate platform admin via WEB_ADMIN_KEY (or BOT_TOKEN fallback when WEB_ADMIN_KEY is unset)."""
    _check_same_origin(request)
    expected, source = _admin_access_key_and_source()
    if not expected:
        raise HTTPException(status_code=503, detail="Admin access key login is not enabled.")
    provided = (payload.access_key or "").strip().strip('"').strip("'").strip("`")
    if source == "bot_token" and provided.lower().startswith("bot") and ":" in provided[3:]:
        # Support tokens accidentally copied with a URL 'bot' prefix (e.g. bot123456:ABC...)
        provided = provided[3:]
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        if source == "bot_token":
            bot_user = getattr(config, "BOT_USERNAME", "")
            bot_hint = f"@{bot_user} " if bot_user else ""
            raise HTTPException(
                status_code=401,
                detail=f"Invalid Bot Token. WEB_ADMIN_KEY is not set on this web server, so enter the Telegram Bot Token for {bot_hint}from @BotFather.",
            )
        raise HTTPException(status_code=401, detail="Invalid WEB_ADMIN_KEY.")

    expires_at = int(time.time()) + DASHBOARD_SESSION_SECONDS
    response = JSONResponse({"authenticated": True, "is_admin": True, "auth_method": "admin_key"})
    response.set_cookie(
        ADMIN_AUTH_COOKIE_NAME,
        _create_admin_key_session(expires_at),
        max_age=DASHBOARD_SESSION_SECONDS,
        httponly=True,
        secure=_is_https_request(request),
        samesite="strict",
        path="/",
    )
    return response

@app.post("/api/admin/logout", response_class=JSONResponse)
async def admin_logout(request: Request) -> JSONResponse:
    """Sign out of both admin key session and Telegram dashboard session."""
    _check_same_origin(request)
    response = JSONResponse({"authenticated": False, "is_admin": False})
    secure_flag = _is_https_request(request)
    for cookie_name in (ADMIN_AUTH_COOKIE_NAME, AUTH_COOKIE_NAME):
        response.delete_cookie(
            cookie_name,
            path="/",
            secure=secure_flag,
            httponly=True,
            samesite="strict",
        )
    return response

@app.get("/api/admin/overview", response_class=JSONResponse)
async def get_admin_platform_overview(request: Request) -> Dict[str, Any]:
    """Authenticated platform-admin inventory of new dorms, users, fines, and AI coverage."""
    auth_ctx = _require_platform_admin(request)
    from services.ai_service import get_available_ai_providers

    overview = await db.get_admin_overview()
    providers = get_available_ai_providers(allow_env_fallback=True)
    return {
        "status": "online",
        "service": "Dorm Inspector Bot",
        "uptime": format_uptime(get_uptime_seconds()),
        "current_date": config.get_current_date().strftime("%A, %b %d, %Y"),
        "timezone": str(config.TIMEZONE),
        "database": {
            "engine": "PostgreSQL" if db.is_postgres() else "SQLite",
            "status": "connected",
        },
        "ai": {
            "server_ai_set": len(providers) > 0,
            "server_providers": providers,
            "dorms_with_ai": overview["summary"]["dorms_with_ai"],
        },
        "auth": {
            "method": auth_ctx["auth_method"],
            "user_id": auth_ctx["user_id"],
        },
        **overview,
    }

@app.post("/api/admin/dorms/{dorm_id}/rotate-code", response_class=JSONResponse)
async def admin_rotate_dorm_code(request: Request, dorm_id: int) -> Dict[str, Any]:
    """Generate a new unique dorm code for the selected dorm."""
    _check_same_origin(request)
    _require_platform_admin(request)
    ok, result = await db.admin_rotate_dorm_code(dorm_id)
    if not ok:
        raise HTTPException(status_code=404, detail=result)
    return {"ok": True, "dorm_id": dorm_id, "dorm_code": result}

@app.post("/api/admin/dorms/{dorm_id}/clear-fines", response_class=JSONResponse)
async def admin_clear_dorm_fines(request: Request, dorm_id: int) -> Dict[str, Any]:
    """Mark all unpaid fines for a dorm as paid."""
    _check_same_origin(request)
    auth_ctx = _require_platform_admin(request)
    admin_uid = int(auth_ctx.get("user_id") or 0)
    ok, cleared = await db.admin_clear_dorm_fines(dorm_id, admin_uid)
    if not ok:
        raise HTTPException(status_code=404, detail="Dorm not found.")
    return {"ok": True, "dorm_id": dorm_id, "cleared_count": cleared}

@app.post("/api/admin/dorms/{dorm_id}/clear-ai", response_class=JSONResponse)
async def admin_clear_dorm_ai_key(request: Request, dorm_id: int) -> Dict[str, Any]:
    """Remove a dorm's custom AI key so it falls back to server defaults."""
    _check_same_origin(request)
    _require_platform_admin(request)
    dorm = await db.get_dorm(dorm_id)
    if not dorm:
        raise HTTPException(status_code=404, detail="Dorm not found.")
    await db.set_dorm_ai_key(dorm_id, None)
    return {"ok": True, "dorm_id": dorm_id}

class _HttpTelegramBot:
    """Lightweight async Telegram Bot API client for standalone web processes when BOT_TOKEN is set."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"

    @staticmethod
    def _serialize_reply_markup(reply_markup: Any) -> Optional[Dict[str, Any]]:
        if reply_markup is None:
            return None
        if isinstance(reply_markup, dict):
            return reply_markup
        if hasattr(reply_markup, "to_dict"):
            return reply_markup.to_dict()
        return None

    async def _post(self, method: str, payload: Dict[str, Any], files: Optional[Dict[str, Any]] = None) -> Any:
        from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

        url = f"{self.base_url}/{method}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            if files:
                data = {
                    k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                    for k, v in payload.items()
                    if v is not None
                }
                resp = await client.post(url, data=data, files=files)
            else:
                clean_payload = {k: v for k, v in payload.items() if v is not None}
                resp = await client.post(url, json=clean_payload)

        try:
            body = resp.json()
        except Exception:
            body = {}

        if resp.status_code == 200 and body.get("ok"):
            return body.get("result")

        desc = str(body.get("description") or resp.text or f"HTTP {resp.status_code}")
        err_code = body.get("error_code", resp.status_code)
        params = body.get("parameters") or {}
        if err_code == 429 or "retry_after" in params:
            raise RetryAfter(int(params.get("retry_after", 2)))
        if err_code == 403 or "forbidden" in desc.lower() or "blocked" in desc.lower() or "kicked" in desc.lower():
            raise Forbidden(desc)
        if err_code == 400:
            raise BadRequest(desc)
        raise TelegramError(desc)

    async def get_me(self) -> SimpleNamespace:
        result = await self._post("getMe", {})
        result = result or {}
        return SimpleNamespace(
            id=result.get("id", 0),
            username=result.get("username", ""),
            first_name=result.get("first_name", ""),
        )

    async def send_message(self, **kwargs: Any) -> Any:
        payload = dict(kwargs)
        if "reply_markup" in payload:
            payload["reply_markup"] = self._serialize_reply_markup(payload["reply_markup"])
        return await self._post("sendMessage", payload)

    async def send_photo(self, chat_id: int, photo: Any, **kwargs: Any) -> Any:
        payload = {"chat_id": chat_id, **kwargs}
        if "reply_markup" in payload:
            payload["reply_markup"] = self._serialize_reply_markup(payload["reply_markup"])
        if hasattr(photo, "read"):
            photo_bytes = photo.read()
            files = {"photo": ("photo.jpg", photo_bytes, "image/jpeg")}
            return await self._post("sendPhoto", payload, files=files)
        payload["photo"] = photo
        return await self._post("sendPhoto", payload)

    async def get_file(self, file_id: str) -> SimpleNamespace:
        result = await self._post("getFile", {"file_id": file_id})
        rel_path = (result or {}).get("file_path") or ""
        full_url = f"https://api.telegram.org/file/bot{self.token}/{rel_path.lstrip('/')}" if rel_path else ""
        return SimpleNamespace(file_path=full_url)


def _get_telegram_bot() -> Any:
    """Return active application bot or an HTTP Bot API client backed by BOT_TOKEN."""
    bot = getattr(app.state, "telegram_bot", None)
    if bot is not None:
        return bot
    token = (getattr(config, "BOT_TOKEN", "") or "").strip()
    if token:
        return _HttpTelegramBot(token)
    return None


@app.post("/api/admin/dorms/{dorm_id}/announce-week", response_class=JSONResponse)
async def admin_announce_dorm_week(request: Request, dorm_id: int) -> Dict[str, Any]:
    """Activate current week (if pending future Monday with no weeks) and push its announcement now."""
    _check_same_origin(request)
    _require_platform_admin(request)
    dorm = await db.get_dorm(dorm_id)
    if not dorm:
        raise HTTPException(status_code=404, detail="Dorm not found.")

    telegram_bot = _get_telegram_bot()
    if not telegram_bot:
        raise HTTPException(status_code=503, detail="Bot connection is not active on this server (BOT_TOKEN missing).")

    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    if not pairs or not members:
        raise HTTPException(status_code=409, detail="Dorm has no configured cleaning pairs or members.")

    current_monday = config.get_monday_of_week(config.get_current_date()).isoformat()
    cur_start = (dorm.get("start_date") or "").strip()
    if dorm.get("status") != "active":
        await db.update_dorm_status(dorm_id, "active")
    if not cur_start or cur_start > current_monday:
        history = await db.get_history(limit=1, dorm_id=dorm_id)
        if not history:
            await db.update_dorm_settings(dorm_id, start_date=current_monday)

    from scheduler import send_dorm_announcement
    sent, detail = await send_dorm_announcement(SimpleNamespace(bot=telegram_bot), dorm_id)
    if not sent:
        raise HTTPException(status_code=409, detail=detail)
    return {"ok": True, "dorm_id": dorm_id, "detail": detail}

_broadcast_state: Dict[str, Any] = {
    "running": False,
    "status": "idle",
    "audience": "both",
    "total": 0,
    "sent": 0,
    "blocked": 0,
    "failed": 0,
    "started_at": None,
    "finished_at": None,
    "error": None,
    "preview": "",
}
_broadcast_task: Optional[asyncio.Task] = None


class AdminBroadcastRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=3800)
    audience: str = Field(default="both")
    include_channel_button: bool = Field(default=True)
    test_only: bool = Field(default=False)


def _build_broadcast_markup(include_channel_button: bool):
    if not include_channel_button:
        return None
    channel_url = (getattr(config, "ANNOUNCEMENT_CHANNEL_URL", "") or "https://t.me/tinat_et").strip()
    if not channel_url:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton("📢 Join Announcement Channel", url=channel_url)]])


async def _send_broadcast_item(
    telegram_bot: Any,
    chat_id: int,
    text: str,
    reply_markup: Any = None,
    topic_id: Optional[int] = None,
    is_group: bool = False,
) -> str:
    """Send a single broadcast message with RetryAfter + thread fallback. Returns 'sent'|'blocked'|'failed'."""
    from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

    kwargs: Dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if is_group and topic_id:
        kwargs["message_thread_id"] = topic_id

    for attempt in range(2):
        try:
            await telegram_bot.send_message(**kwargs)
            return "sent"
        except RetryAfter as ra:
            if attempt == 0:
                await asyncio.sleep(min(float(getattr(ra, "retry_after", 2)) + 0.5, 15.0))
                continue
            return "failed"
        except Forbidden:
            return "blocked"
        except BadRequest as be:
            err_l = str(be).lower()
            if is_group and "message_thread_id" in kwargs and ("thread" in err_l or "topic" in err_l):
                kwargs.pop("message_thread_id", None)
                continue
            if "blocked" in err_l or "chat not found" in err_l or "deactivated" in err_l or "kicked" in err_l:
                return "blocked"
            return "failed"
        except TelegramError:
            return "failed"
        except RuntimeError:
            token = (getattr(config, "BOT_TOKEN", "") or "").strip()
            if token and not isinstance(telegram_bot, _HttpTelegramBot) and attempt == 0:
                telegram_bot = _HttpTelegramBot(token)
                continue
            return "failed"
        except Exception:
            return "failed"
    return "failed"


async def _run_admin_broadcast(
    telegram_bot: Any,
    targets: List[Tuple[int, Optional[int], bool]],
    text: str,
    reply_markup: Any,
) -> None:
    try:
        for idx, (chat_id, topic_id, is_group) in enumerate(targets):
            outcome = await _send_broadcast_item(
                telegram_bot=telegram_bot,
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                topic_id=topic_id,
                is_group=is_group,
            )
            if outcome == "sent":
                _broadcast_state["sent"] += 1
            elif outcome == "blocked":
                _broadcast_state["blocked"] += 1
            else:
                _broadcast_state["failed"] += 1
            if idx < len(targets) - 1:
                await asyncio.sleep(0.05)
        _broadcast_state["status"] = "completed"
    except Exception as exc:
        logger.error("Admin broadcast background error: %s", exc)
        _broadcast_state["status"] = "failed"
        _broadcast_state["error"] = str(exc)
    finally:
        _broadcast_state["running"] = False
        _broadcast_state["finished_at"] = datetime.now(timezone.utc).isoformat()


@app.get("/api/admin/broadcast/status", response_class=JSONResponse)
async def admin_broadcast_status(request: Request) -> Dict[str, Any]:
    """Return current or latest platform-admin broadcast delivery status."""
    _require_platform_admin(request)
    return {"ok": True, **_broadcast_state}


@app.post("/api/admin/broadcast", response_class=JSONResponse)
async def admin_start_broadcast(request: Request, payload: AdminBroadcastRequest) -> Dict[str, Any]:
    """Send a test DM or launch an async throttled broadcast to DM users and/or dorm groups."""
    global _broadcast_task
    _check_same_origin(request)
    auth_ctx = _require_platform_admin(request)

    telegram_bot = _get_telegram_bot()
    if not telegram_bot:
        raise HTTPException(status_code=503, detail="Bot connection is not active on this server (BOT_TOKEN missing).")

    text = payload.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Broadcast message cannot be empty.")

    audience = (payload.audience or "both").strip().lower()
    if audience not in ("dms", "groups", "both"):
        raise HTTPException(status_code=400, detail="Audience must be 'dms', 'groups', or 'both'.")

    markup = _build_broadcast_markup(payload.include_channel_button)

    if payload.test_only:
        test_target = int(auth_ctx.get("user_id") or 0) or int(getattr(config, "ADMIN_ID", 0) or 0)
        if test_target <= 0:
            raise HTTPException(status_code=400, detail="No admin Telegram ID is configured for test preview.")
        outcome = await _send_broadcast_item(
            telegram_bot=telegram_bot,
            chat_id=test_target,
            text=text,
            reply_markup=markup,
            is_group=False,
        )
        if outcome != "sent":
            raise HTTPException(status_code=502, detail=f"Test DM delivery failed ({outcome}). Start a DM with the bot first.")
        return {"ok": True, "test_only": True, "sent": 1, "target_id": test_target}

    if _broadcast_state.get("running"):
        raise HTTPException(status_code=409, detail="A broadcast is already running. Wait for it to finish.")

    targets: List[Tuple[int, Optional[int], bool]] = []
    seen_chat_ids: Set[int] = set()

    if audience in ("groups", "both"):
        for dorm in await db.get_all_active_dorms():
            gid = int(dorm["dorm_id"])
            if gid not in seen_chat_ids:
                seen_chat_ids.add(gid)
                targets.append((gid, dorm.get("topic_id"), True))

    if audience in ("dms", "both"):
        for dm_cid in await db.get_broadcast_dm_chat_ids():
            if dm_cid not in seen_chat_ids:
                seen_chat_ids.add(dm_cid)
                targets.append((dm_cid, None, False))

    if not targets:
        raise HTTPException(status_code=404, detail="No eligible recipients found for the selected audience.")

    _broadcast_state.update({
        "running": True,
        "status": "running",
        "audience": audience,
        "total": len(targets),
        "sent": 0,
        "blocked": 0,
        "failed": 0,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "error": None,
        "preview": text[:120],
    })
    _broadcast_task = asyncio.create_task(_run_admin_broadcast(telegram_bot, targets, text, markup))
    return {"ok": True, "started": True, **_broadcast_state}


@app.delete("/api/admin/dorms/{dorm_id}", response_class=JSONResponse)
async def admin_delete_dorm(request: Request, dorm_id: int) -> Dict[str, Any]:
    """Permanently remove a dorm and its dorm-scoped records."""
    _check_same_origin(request)
    _require_platform_admin(request)
    ok, info = await db.admin_delete_dorm(dorm_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Dorm not found.")
    return {
        "ok": True,
        "dorm_id": dorm_id,
        "dorm_name": info.get("dorm_name") or f"Dorm {dorm_id}",
    }

@app.delete("/api/admin/dorms/{dorm_id}/members/{user_id}", response_class=JSONResponse)
async def admin_delete_dorm_member(request: Request, dorm_id: int, user_id: int) -> Dict[str, Any]:
    """Remove a member from a dorm and reconcile dorm pairs/admin ownership."""
    _check_same_origin(request)
    _require_platform_admin(request)
    ok, info = await db.admin_remove_dorm_member(dorm_id, user_id)
    if not ok:
        raise HTTPException(status_code=404, detail=info.get("error") or "Member not found.")
    return {"ok": True, **info}

@app.delete("/api/admin/users/{user_id}", response_class=JSONResponse)
async def admin_delete_standalone_user(request: Request, user_id: int) -> Dict[str, Any]:
    """Delete a DM-only user record when they do not belong to any dorm."""
    _check_same_origin(request)
    _require_platform_admin(request)
    ok, info = await db.admin_delete_standalone_user(user_id)
    if not ok:
        detail = info.get("error") or "User not found."
        status_code = 409 if "still belongs" in detail else 404
        raise HTTPException(status_code=status_code, detail=detail)
    return {"ok": True, **info}

@app.get("/api/status", response_class=JSONResponse)
async def get_system_status(request: Request) -> Dict[str, Any]:
    """Authenticated global system status and aggregated platform metrics."""
    _require_dashboard_user(request)
    active_dorms = await db.get_all_active_dorms()
    
    total_members = 0
    total_fines_etb = 0
    for d in active_dorms:
        d_id = d["dorm_id"]
        members = await db.get_dorm_members(d_id)
        total_members += len(members)
        fines = await db.get_unpaid_fines_summary(d_id)
        total_fines_etb += sum(f.get("total_unpaid", 0) for f in fines)

    return {
        "status": "online",
        "service": "Dorm Inspector Bot",
        "version": "2.0.0",
        "uptime": format_uptime(get_uptime_seconds()),
        "uptime_seconds": get_uptime_seconds(),
        "current_date": config.get_current_date().strftime("%A, %b %d, %Y"),
        "timezone": str(config.TIMEZONE),
        "database": {
            "engine": "PostgreSQL (Persistent Cloud Database)" if db.is_postgres() else "SQLite WAL (Concurrent Multi-Tenant)",
            "status": "connected"
        },
        "stats": {
            "active_dorms_count": len(active_dorms),
            "total_members_count": total_members,
            "total_unpaid_fines_etb": total_fines_etb
        }
    }

@app.get("/api/dorms", response_class=JSONResponse)
async def list_active_dorms(request: Request) -> Any:
    """Authenticated endpoint returning summary list of active dorm rooms."""
    user_id = _require_dashboard_user(request)
    dorms = await db.get_all_active_dorms()
    results = []
    current_date = config.get_current_date()

    for d in dorms:
        d_id = d["dorm_id"]
        member = await db.get_dorm_member(d_id, user_id)
        if not member and user_id != d.get("admin_id") and user_id != getattr(config, "ADMIN_ID", 0):
            continue
        pairs = await db.get_dorm_pairs(d_id)
        members = await db.get_dorm_members(d_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}
        
        week_info = get_dorm_week_info(d, pairs, members_by_id, target_date=current_date)
        week_record = await db.get_week(week_info.week_start, dorm_id=d_id) if week_info else None
        _, eff_names, _, _ = get_effective_cleaners(week_info, week_record, members_by_id)
        cleaner1_name = eff_names[0] if len(eff_names) > 0 else "No cleaner assigned"
        cleaner2_name = eff_names[1] if len(eff_names) > 1 else ""
        if not week_info or week_info.week_number < 1:
            duty_status = f"Starts {d.get('start_date', 'Soon')}"
        else:
            duty_status = "In Progress"
            if week_record:
                f_status = week_record.get("final_status", "pending")
                p_status = week_record.get("photo_status", "none")
                if f_status == "completed" or p_status == "approved":
                    cleaned_at = config.format_local_datetime(
                        week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
                    )
                    duty_status = "Cleaned & Approved"
                    if cleaned_at:
                        duty_status += f" • Cleaned at {cleaned_at}"
                elif f_status == "fined":
                    duty_status = "Fined"
                elif p_status == "submitted":
                    cleaned_at = config.format_local_datetime(
                        week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
                    )
                    duty_status = f"Cleaned at {cleaned_at} • Photo Review Pending" if cleaned_at else "Photo Review Pending"

        results.append({
            "dorm_id": d_id,
            "dorm_name": d["dorm_name"],
            "dorm_code": _dorm_dashboard_code(d),
            "admin_id": d["admin_id"],
            "fine_amount": d["fine_amount"],
            "start_date": d.get("start_date") or getattr(config, "START_DATE_STR", "2026-11-23"),
            "member_count": len(members),
            "pair_count": len(pairs),
            "current_week": week_info.week_number if week_info else 0,
            "cleaner1": cleaner1_name,
            "cleaner2": cleaner2_name,
            "duty_status": duty_status
        })

    return results

@app.get("/api/dorms/default", response_class=JSONResponse)
async def get_default_dorm(request: Request) -> Dict[str, Any]:
    """Retrieve detailed live metrics for the default dorm only (never falls back to other dorms)."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    dorm = await db.get_dorm(default_gid)
    if not dorm:
        raise HTTPException(status_code=404, detail="Default dorm not found in system")
    await _require_dorm_member(request, dorm)
    return await get_dorm_detail(str(dorm["dorm_id"]), request)

@app.get("/api/dorms/{dorm_identifier}", response_class=JSONResponse)
async def get_dorm_detail(dorm_identifier: str, request: Request = None) -> Dict[str, Any]:
    """Detailed live metrics for a dorm by its private dorm_code (or default dorm ID)."""
    dorm = None
    clean_id = dorm_identifier.strip()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if clean_id.lower() == "default":
        dorm = await db.get_dorm(default_gid)
    else:
        try:
            dorm_int = int(clean_id)
            if dorm_int == default_gid:
                dorm = await db.get_dorm(dorm_int)
        except ValueError:
            pass

        if not dorm:
            dorm = await db.get_dorm_by_code(clean_id)

    if not dorm:
        raise HTTPException(status_code=404, detail=f"Dorm '{dorm_identifier}' not found")
    if request is not None:
        await _require_dorm_member(request, dorm)

    dorm_id = dorm["dorm_id"]
    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    current_date = config.get_current_date()
    interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    is_solo_dorm = int(dorm.get("cleaners_per_week") or 2) == 1
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, target_date=current_date)
    week_record = (
        await db.ensure_active_week(dorm, pairs, members, week_info)
        if (week_info and week_info.week_number >= 1)
        else (await db.get_week(week_info.week_start, dorm_id=dorm_id) if week_info else None)
    )

    # Current duty status determination
    approver_name = "Not yet assigned"

    if not week_info or week_info.week_number < 1:
        start_d = dorm.get("start_date") or getattr(config, "START_DATE_STR", "Nov 23")
        duty_state = f"Schedule starts Monday, {start_d}"
        status_code = "not_started"
    else:
        deadline_label = (
            f"Deadline Friday {week_info.friday_date.strftime('%b %d')} 8:00 PM"
            if interval_weeks > 1
            else "Deadline Friday 8:00 PM"
        )
        duty_state = f"In progress ({deadline_label})"
        status_code = "in_progress"

        if week_record:
            if week_record.get("approver_id"):
                approver_name = members_by_id.get(week_record["approver_id"], f"ID {week_record['approver_id']}")
            f_status = week_record.get("final_status", "pending")
            p_status = week_record.get("photo_status", "none")
            cleaned_at = config.format_local_datetime(
                week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
            )
            if f_status == "completed" or p_status == "approved":
                rating = week_record.get("rating", 5)
                when = f" • Cleaned at {cleaned_at}" if cleaned_at else ""
                bonus = week_record.get("early_bonus", 0)
                bonus_text = f" • +{bonus} early bonus tokens" if bonus else ""
                duty_state = f"Cleaned & Approved ({rating}★ Stars){when}{bonus_text}"
                status_code = "completed"
            elif f_status == "fined":
                duty_state = f"Missed Deadline (Fined {dorm.get('fine_amount', 100)} ETB)"
                status_code = "fined"
            elif p_status == "submitted":
                duty_state = (
                    f"Cleaned at {cleaned_at} • Photo Submitted (Review Pending)"
                    if cleaned_at else "Photo Submitted (Review Pending)"
                )
                status_code = "submitted"
            elif p_status == "rejected":
                duty_state = (
                    f"Photo Rejected (Needs Recleaning; last cleaned at {cleaned_at})"
                    if cleaned_at else "Photo Rejected (Needs Recleaning)"
                )
                status_code = "rejected"
            elif week_record.get("done_reported"):
                reporter_word = "Cleaner" if is_solo_dorm else "Cleaners"
                duty_state = (
                    f"{reporter_word} Reported Cleaned at {cleaned_at} (Photo Awaited)"
                    if cleaned_at else f"{reporter_word} Reported Done (Photo Awaited)"
                )
                status_code = "done_reported"

    # Next 4 cycles schedule preview (reflect active DB swap overrides for the current cycle)
    schedule_preview = []
    if pairs:
        base_monday = (
            week_info.monday_date
            if (week_info and week_info.week_number >= 1)
            else config.get_monday_of_week(current_date)
        )
        from datetime import timedelta
        for i in range(4):
            tgt_monday = base_monday + timedelta(weeks=i * interval_weeks)
            fw = get_dorm_week_info(dorm, pairs, members_by_id, target_date=tgt_monday)
            if fw:
                is_cur_wk = bool(
                    (week_info and week_info.week_number >= 1 and fw.week_start == week_info.week_start)
                    or (not (week_info and week_info.week_number >= 1) and i == 0)
                )
                wk_rec = week_record if (is_cur_wk and week_record) else (
                    await db.get_week(fw.week_start, dorm_id=dorm_id) if is_cur_wk else None
                )
                _, fw_names, fw_disp, _ = get_effective_cleaners(fw, wk_rec, members_by_id)
                schedule_preview.append({
                    "week_number": fw.week_number,
                    "week_start": fw.week_start,
                    "monday": fw.monday_date.strftime("%b %d"),
                    "friday": fw.friday_date.strftime("%b %d"),
                    "cleaner1": fw_names[0] if len(fw_names) > 0 else "No cleaner assigned",
                    "cleaner2": fw_names[1] if len(fw_names) > 1 else "",
                    "cleaner3": fw_names[2] if len(fw_names) > 2 else "",
                    "cleaners_display": fw_disp,
                    "cleaners": fw_names,
                    "is_current": is_cur_wk,
                    "interval_weeks": interval_weeks,
                })

    leaderboard = await db.get_tsidat_leaderboard(dorm_id)
    fines = await db.get_unpaid_fines_summary(dorm_id)
    history = await db.get_history(limit=6, dorm_id=dorm_id)

    formatted_history = []
    for h in history:
        c1 = members_by_id.get(h["cleaner1_id"], f"ID {h['cleaner1_id']}")
        c2 = members_by_id.get(h["cleaner2_id"], f"ID {h['cleaner2_id']}") if h.get("cleaner2_id") else ""
        c3 = members_by_id.get(h.get("cleaner3_id", 0), f"ID {h.get('cleaner3_id', 0)}") if h.get("cleaner3_id") else ""
        c_names = [n for n in (c1, c2, c3) if n]
        formatted_history.append({
            "week_number": h["week_number"],
            "week_start": h["week_start"],
            "cleaner1": c1,
            "cleaner2": c2,
            "cleaner3": c3,
            "cleaners_display": " & ".join(c_names),
            "final_status": h.get("final_status", "pending"),
            "rating": h.get("rating")
        })

    if week_info:
        _, cleaner_names_list, cleaners_disp, _ = get_effective_cleaners(week_info, week_record, members_by_id)
    else:
        cleaner_names_list = []
        cleaners_disp = "Schedule not configured"

    return {
        "dorm_id": dorm_id,
        "dorm_name": dorm["dorm_name"],
        "dorm_code": _dorm_dashboard_code(dorm),
        "cleaners_per_week": dorm.get("cleaners_per_week", 2),
        "cycle_interval_weeks": interval_weeks,
        "fine_amount": dorm.get("fine_amount", 100),
        "status": dorm.get("status", "active"),
        "members": [{"user_id": m["user_id"], "name": m["name"], "is_admin": m.get("is_admin", 0)} for m in members],
        "current_week": {
            "week_number": week_info.week_number if week_info else 0,
            "week_start": week_info.week_start if week_info else "",
            "cleaner1": cleaner_names_list[0] if len(cleaner_names_list) > 0 else "No cleaner assigned",
            "cleaner2": cleaner_names_list[1] if len(cleaner_names_list) > 1 else "",
            "cleaner3": cleaner_names_list[2] if len(cleaner_names_list) > 2 else "",
            "cleaners_display": cleaners_disp,
            "cleaners": cleaner_names_list,
            "approver": approver_name,
            "duty_state": duty_state,
            "status_code": status_code,
            "photo_status": week_record.get("photo_status", "none") if week_record else "none",
            "final_status": week_record.get("final_status", "pending") if week_record else "pending",
            "done_reported": bool(week_record.get("done_reported", 0)) if week_record else False,
            "done_reported_at": week_record.get("done_reported_at") if week_record else None,
            "photo_submitted_at": week_record.get("photo_submitted_at") if week_record else None,
            "cleaned_at_display": config.format_local_datetime(
                (week_record.get("done_reported_at") or week_record.get("photo_submitted_at"))
                if week_record else None
            ),
            "early_bonus": week_record.get("early_bonus", 0) if week_record else 0,
            "rating": week_record.get("rating") if week_record else None,
            "review_text": week_record.get("review_text") if week_record else None
        },
        "schedule": schedule_preview,
        "leaderboard": leaderboard,
        "fines": fines,
        "history": formatted_history
    }

@app.get("/api/dorms/code/{dorm_code}", response_class=JSONResponse)
async def get_dorm_by_code_endpoint(dorm_code: str) -> Dict[str, Any]:
    """Return read-only dorm details to clients presenting the dorm's private access code."""
    raw = (dorm_code or "").replace("`", "").replace("'", "").replace('"', '').replace("#", "").strip()
    clean_code = raw.upper()
    if not clean_code:
        raise HTTPException(status_code=400, detail="Dorm code cannot be empty")
    dorm = await db.get_dorm_by_code(clean_code)
    if not dorm:
        raise HTTPException(status_code=404, detail=f"Dorm with code '{dorm_code}' not found")
    return await get_dorm_detail(dorm["dorm_code"])

@app.get("/api/dorms/code/{dorm_code}/events")
async def stream_dorm_events(dorm_code: str, request: Request) -> StreamingResponse:
    """Stream updates to clients presenting the dorm's private access code."""
    raw = (dorm_code or "").replace("`", "").replace("'", "").replace('"', '').replace("#", "").strip()
    clean_code = raw.upper()
    if not clean_code:
        raise HTTPException(status_code=400, detail="Dorm code cannot be empty")
    dorm = await db.get_dorm_by_code(clean_code)
    if not dorm:
        raise HTTPException(status_code=404, detail=f"Dorm with code '{dorm_code}' not found")
    dorm_id = dorm["dorm_id"]

    async def event_stream():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        entry = (loop, queue)
        with _sse_lock:
            _dorm_sse_subscribers.setdefault(dorm_id, set()).add(entry)
        try:
            yield "retry: 3000\nevent: connected\ndata: {\"ok\": true}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"event: dorm_updated\ndata: {json.dumps({'dorm_id': dorm_id})}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with _sse_lock:
                subs = _dorm_sse_subscribers.get(dorm_id)
                if subs:
                    subs.discard(entry)
                    if not subs:
                        _dorm_sse_subscribers.pop(dorm_id, None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )

@app.get("/api/auth/config", response_class=JSONResponse)
async def get_dashboard_auth_config() -> Dict[str, str]:
    return {"bot_username": getattr(config, "BOT_USERNAME", "")}

@app.post("/api/auth/telegram", response_class=JSONResponse)
async def telegram_dashboard_login(request: Request) -> JSONResponse:
    _check_same_origin(request)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Telegram login payload.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Telegram login payload.")

    user_id = _verify_telegram_login(payload)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Telegram authentication could not be verified.")

    expires_at = int(time.time()) + DASHBOARD_SESSION_SECONDS
    response = JSONResponse({"authenticated": True, "user_id": user_id})
    response.set_cookie(
        AUTH_COOKIE_NAME,
        _create_dashboard_session(user_id, expires_at),
        max_age=DASHBOARD_SESSION_SECONDS,
        httponly=True,
        secure=_is_https_request(request),
        samesite="strict",
        path="/"
    )
    return response

@app.get("/api/auth/me", response_class=JSONResponse)
async def dashboard_current_user(request: Request) -> Dict[str, Any]:
    user_id = _dashboard_session_user_id(request)
    return {"authenticated": user_id is not None, "user_id": user_id}

@app.post("/api/auth/logout", response_class=JSONResponse)
async def telegram_dashboard_logout(request: Request) -> JSONResponse:
    _check_same_origin(request)
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(
        AUTH_COOKIE_NAME,
        path="/",
        secure=_is_https_request(request),
        httponly=True,
        samesite="strict"
    )
    return response

@app.get("/api/dorms/code/{dorm_code}/review", response_class=JSONResponse)
async def get_dashboard_review_state(dorm_code: str, request: Request) -> Dict[str, Any]:
    user_id = _dashboard_session_user_id(request)
    if user_id is None:
        return {"authenticated": False, "can_approve": False}
    try:
        dorm, week_info, week_record = await _get_review_context(dorm_code, None, user_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            return {"authenticated": True, "can_approve": False}
        raise

    is_pending = (
        week_record.get("final_status") == "pending"
        and week_record.get("photo_status") == "submitted"
        and bool(week_record.get("photo_file_id"))
    )
    return {
        "authenticated": True,
        "can_approve": is_pending,
        "week_start": week_info.week_start,
        "photo_url": (
            f"/api/dorms/code/{dorm['dorm_code']}/photo?week_start={week_info.week_start}"
            if is_pending else None
        )
    }

@app.get("/api/dorms/code/{dorm_code}/photo")
async def get_dashboard_review_photo(
    dorm_code: str,
    week_start: str,
    request: Request
) -> Response:
    user_id = _require_dashboard_user(request)
    _, _, week_record = await _get_review_context(dorm_code, week_start, user_id)
    if (
        week_record.get("final_status") != "pending"
        or week_record.get("photo_status") != "submitted"
        or not week_record.get("photo_file_id")
    ):
        raise HTTPException(status_code=404, detail="No pending review photo is available.")

    telegram_bot = _get_telegram_bot()
    if not telegram_bot:
        raise HTTPException(status_code=503, detail="Photo review is unavailable until the bot is connected.")
    try:
        telegram_file = await telegram_bot.get_file(week_record["photo_file_id"])
        if not telegram_file.file_path:
            raise HTTPException(status_code=502, detail="Telegram did not return a photo path.")
        async with httpx.AsyncClient(timeout=15) as client:
            photo_response = await client.get(telegram_file.file_path)
        if photo_response.status_code != 200:
            raise HTTPException(status_code=502, detail="Telegram could not provide the review photo.")
        media_type = photo_response.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip().lower()
        file_lower = (telegram_file.file_path or "").lower()
        if not media_type.startswith("image/"):
            raw_head = photo_response.content[:16]
            if file_lower.endswith(".png") or raw_head.startswith(b"\x89PNG\r\n\x1a\n"):
                media_type = "image/png"
            elif file_lower.endswith(".webp") or (raw_head.startswith(b"RIFF") and raw_head[8:12] == b"WEBP"):
                media_type = "image/webp"
            elif file_lower.endswith(".gif") or raw_head.startswith((b"GIF87a", b"GIF89a")):
                media_type = "image/gif"
            elif file_lower.endswith((".heic", ".heif")):
                media_type = "image/heic"
            elif file_lower.endswith((".jpg", ".jpeg", ".bmp")) or raw_head.startswith(b"\xff\xd8\xff"):
                media_type = "image/jpeg"
            else:
                raise HTTPException(status_code=502, detail="Telegram returned an invalid review image.")
        return Response(
            content=photo_response.content,
            media_type=media_type,
            headers={"Cache-Control": "no-store"}
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Could not retrieve review photo from Telegram: %s", exc)
        raise HTTPException(status_code=502, detail="Could not retrieve the review photo.") from exc

@app.post("/api/dorms/code/{dorm_code}/approve", response_class=JSONResponse)
async def approve_duty_from_dashboard(
    dorm_code: str,
    request: Request,
    approval: DashboardApprovalRequest
) -> Dict[str, Any]:
    _check_same_origin(request)
    user_id = _require_dashboard_user(request)
    dorm, _, week_record = await _get_review_context(dorm_code, approval.week_start, user_id)
    if (
        week_record.get("final_status") != "pending"
        or week_record.get("photo_status") != "submitted"
        or not week_record.get("photo_file_id")
    ):
        raise HTTPException(status_code=409, detail="There is no pending review photo for this week.")
    telegram_bot = _get_telegram_bot()
    if not telegram_bot:
        raise HTTPException(status_code=503, detail="Approval is unavailable until the bot is connected.")

    from handlers.approval import RATING_COMMENTS, publish_approved_cleaning
    review_text = (approval.review_text or "").strip() or RATING_COMMENTS[approval.rating]
    reward = await db.approve_week_and_award_tokens(
        approval.week_start,
        dorm_id=dorm["dorm_id"],
        rating=approval.rating,
        review_text=review_text
    )
    if reward is None:
        raise HTTPException(status_code=409, detail="This photo was already reviewed or the week is closed.")
    await publish_approved_cleaning(
        SimpleNamespace(bot=telegram_bot),
        dorm["dorm_id"],
        week_record,
        reward,
        rating=approval.rating,
        review_text=review_text,
        approver_name=(await db.get_dorm_member(dorm["dorm_id"], user_id) or {}).get("name", "Reviewer")
    )
    return {
        "approved": True,
        "rating": approval.rating,
        "tokens_each": reward["tokens_each"],
        "early_bonus": reward["early_bonus"],
        "approver_bonus": reward["approver_bonus"]
    }

@app.get("/api/dorms/{dorm_identifier}/schedule", response_class=JSONResponse)
async def get_dorm_schedule(dorm_identifier: str, request: Request) -> List[Dict[str, Any]]:
    """Convenience endpoint returning rotation schedule for a dorm."""
    detail = await get_dorm_detail(dorm_identifier, request)
    return detail.get("schedule", [])

@app.get("/api/dorms/{dorm_identifier}/fines", response_class=JSONResponse)
async def get_dorm_fines(dorm_identifier: str, request: Request) -> List[Dict[str, Any]]:
    """Convenience endpoint returning unpaid fines summary for a dorm."""
    detail = await get_dorm_detail(dorm_identifier, request)
    return detail.get("fines", [])

@app.get("/api/dorms/{dorm_identifier}/leaderboard", response_class=JSONResponse)
async def get_dorm_leaderboard(dorm_identifier: str, request: Request) -> List[Dict[str, Any]]:
    """Convenience endpoint returning Tsidat token leaderboard for a dorm."""
    detail = await get_dorm_detail(dorm_identifier, request)
    return detail.get("leaderboard", [])

@app.get("/fines", include_in_schema=False)
async def redirect_fines():
    return RedirectResponse(url="/", status_code=307)

@app.get("/leaderboard", include_in_schema=False)
async def redirect_leaderboard():
    return RedirectResponse(url="/", status_code=307)

# ---------------------------------------------------------------------------
# Single-Page HTML Dashboard UI (Minimal, Fixed Single-Screen Layout)
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Dorm Inspector • Live Status Dashboard</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    * {
      box-sizing: border-box;
    }
    body {
      background-color: #000000;
      color: #ffffff;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      margin: 0;
      padding: 0;
      -webkit-font-smoothing: antialiased;
      overflow-x: hidden;
    }
    .panel {
      background-color: #050505;
      border: 1px solid rgba(255, 255, 255, 0.16);
    }
    .panel-subtle {
      background-color: #0c0c0c;
      border: 1px solid rgba(255, 255, 255, 0.10);
    }
    .card-scene {
      perspective: 1200px;
      width: 100%;
    }
    .mastercard-3d {
      position: relative;
      width: 100%;
      max-width: 440px;
      min-height: 204px;
      background: radial-gradient(circle at 35% 25%, #181818 0%, #070707 70%, #000000 100%);
      border: 1px solid rgba(255, 255, 255, 0.28);
      border-radius: 18px;
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 10px;
      box-shadow: 0 25px 50px -15px rgba(0, 0, 0, 0.95), 0 0 1px 1px rgba(255, 255, 255, 0.1);
      transform-style: preserve-3d;
      transition: transform 0.12s ease-out, box-shadow 0.2s ease-out;
      cursor: pointer;
      overflow: hidden;
      user-select: none;
    }
    @media (min-width: 640px) {
      .mastercard-3d {
        aspect-ratio: 1.586 / 1;
        padding: 22px 26px;
        gap: 0;
      }
    }
    .mastercard-3d:hover {
      border-color: rgba(255, 255, 255, 0.55);
      box-shadow: 0 30px 60px -15px rgba(255, 255, 255, 0.1), 0 0 25px rgba(255, 255, 255, 0.05);
    }
    .card-glare {
      position: absolute;
      inset: 0;
      border-radius: 18px;
      pointer-events: none;
      background: radial-gradient(circle at 50% 50%, rgba(255, 255, 255, 0.22) 0%, transparent 65%);
      opacity: 0;
      transition: opacity 0.2s ease-out;
    }
    .emv-chip {
      width: 38px;
      height: 29px;
      background: linear-gradient(135deg, #e0e0e0 0%, #888888 50%, #d0d0d0 100%);
      border: 1px solid rgba(255, 255, 255, 0.7);
      border-radius: 7px;
      position: relative;
      overflow: hidden;
      flex-shrink: 0;
      box-shadow: inset 0 1px 2px rgba(255, 255, 255, 0.9), inset 0 -1px 2px rgba(0, 0, 0, 0.6);
    }
    @media (min-width: 640px) {
      .emv-chip {
        width: 46px;
        height: 36px;
      }
    }
    .chip-line-h {
      position: absolute;
      top: 50%;
      left: 0;
      right: 0;
      height: 1px;
      background: rgba(0, 0, 0, 0.45);
    }
    .chip-line-v {
      position: absolute;
      left: 45%;
      top: 0;
      bottom: 0;
      width: 1px;
      background: rgba(0, 0, 0, 0.45);
    }
    .chip-core {
      position: absolute;
      top: 25%;
      left: 22%;
      right: 22%;
      bottom: 25%;
      border: 1px solid rgba(0, 0, 0, 0.45);
      border-radius: 3px;
    }
    ::-webkit-scrollbar { width: 3px; height: 3px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: #262626; border-radius: 3px; }
    ::-webkit-scrollbar-thumb:hover { background: #525252; }
  </style>
</head>
<body class="min-h-screen lg:h-screen lg:overflow-hidden flex flex-col justify-between p-2.5 sm:p-4 text-xs antialiased bg-black text-white">

  <!-- Code Entrance Portal Modal (Single Fixed Page Code Input) -->
  <div id="code-portal-modal" class="hidden fixed inset-0 z-50 bg-black/95 backdrop-blur-md flex items-center justify-center p-4">
    <div class="bg-black border border-white/30 rounded-2xl p-6 sm:p-8 max-w-md w-full shadow-2xl relative">
      <div class="flex items-center justify-between mb-4">
        <div class="flex items-center gap-2">
          <span class="text-xs font-mono uppercase tracking-[0.2em] text-white/60">DORM INSPECTOR</span>
        </div>
        <button id="portal-close-btn" onclick="closePortalModal()" class="text-white/50 hover:text-white text-sm font-mono p-1 cursor-pointer" title="Close">✕</button>
      </div>
      
      <h2 class="text-xl sm:text-2xl font-bold tracking-tight text-white mb-2">ACCESS DORM DASHBOARD</h2>
      <p class="text-xs text-white/60 mb-6 leading-relaxed">
        Enter your dorm code to inspect live cleaning status, duty schedules, fines, and Tsidat token rankings.
      </p>

      <div class="space-y-4">
        <div>
          <label class="block text-[10px] font-mono uppercase tracking-widest text-white/50 mb-1.5">DORM ACCESS CODE</label>
          <div class="relative">
            <input 
              id="portal-code-input" 
              type="text" 
              placeholder="e.g. DORM-101" 
              class="w-full bg-black border border-white/40 focus:border-white rounded-xl px-4 py-3 text-white font-mono uppercase text-sm tracking-wider focus:outline-none transition"
              onkeydown="if(event.key==='Enter') submitPortalCode()"
              autocomplete="off"
              spellcheck="false"
            />
          </div>
        </div>

        <div id="portal-error-text" class="hidden text-xs font-mono text-white/80 bg-white/5 border border-white/20 p-2.5 rounded-lg">
          Dorm code not found.
        </div>

        <div id="portal-auth-controls" class="hidden text-center border border-white/20 rounded-xl p-3">
          <p id="portal-auth-status" class="text-xs text-white/70 mb-2">Sign in with Telegram to access this dorm.</p>
          <div id="telegram-login-container"></div>
        </div>

        <button 
          id="portal-submit-btn" 
          onclick="submitPortalCode()" 
          class="w-full bg-white hover:bg-neutral-200 text-black font-bold text-xs uppercase tracking-widest py-3 rounded-xl transition cursor-pointer"
        >
          VIEW DASHBOARD →
        </button>

        <div class="pt-3 border-t border-white/10 text-center">
          <p class="text-[11px] font-mono text-white/40 leading-normal">
            Need your dorm code? Ask in your dorm Telegram group or type <span class="text-white/80 bg-white/10 px-1 py-0.5 rounded font-bold">/code</span> in the chat.
          </p>
          <a href="/status" class="inline-block mt-2 text-[11px] font-mono text-white/60 hover:text-white underline underline-offset-4">
            View Simple Bot Status →
          </a>
        </div>
      </div>
    </div>
  </div>

  <!-- Minimal Monochrome Top Header Bar -->
  <header class="flex flex-wrap items-center justify-between gap-2.5 px-4 py-2.5 rounded-xl panel mb-3 flex-shrink-0">
    <div class="flex items-center gap-3">
      <div class="w-7 h-7 rounded-lg border border-white/30 flex items-center justify-center text-xs font-mono font-bold bg-white text-black">
        DI
      </div>
      <div>
        <div class="flex items-center gap-2">
          <span class="font-extrabold text-sm text-white tracking-tight uppercase">Dorm Inspector</span>
          <span class="px-1.5 py-0.2 rounded text-[9px] font-mono font-bold bg-white/10 text-white border border-white/30 tracking-widest">LIVE</span>
        </div>
        <p id="header-domain" class="text-[10px] text-white/50 font-mono leading-none">inspector.app.aletcloud.com</p>
      </div>
    </div>

    <!-- Active Dorm & Code Switcher -->
    <div class="flex items-center gap-2">
      <div class="flex items-center gap-1.5 bg-black border border-white/25 rounded-lg px-2.5 py-1">
        <span class="text-white/50 text-xs font-mono">CODE:</span>
        <span id="active-dorm-code-display" class="font-mono font-bold text-white text-xs">--</span>
        <button 
          id="selected-dorm-code-badge" 
          onclick="copyDormCode()" 
          class="ml-1 text-[10px] font-mono text-white/70 hover:text-white px-1.5 py-0.5 rounded border border-white/20 hover:border-white transition"
          title="Click to copy shareable dashboard link"
        >
          COPY 📋
        </button>
      </div>

      <button 
        onclick="openPortalModal(true)" 
        class="px-2.5 py-1 rounded-lg border border-white/30 hover:border-white text-white/80 hover:text-white font-mono text-[11px] transition flex items-center gap-1 cursor-pointer"
        title="Switch to another dorm"
      >
        <span>⇄</span>
        <span>SWITCH DORM</span>
      </button>
    </div>

    <!-- Telemetry Badges & Refresh -->
    <div class="flex items-center gap-3 text-[11px]">
      <div class="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-white/20 bg-white/5 font-mono text-white">
        <span class="w-1.5 h-1.5 rounded-full bg-white animate-pulse"></span>
        <span id="bot-status-text">ONLINE</span>
      </div>
      <div class="hidden sm:flex items-center gap-1 text-white/50 text-[10px] font-mono">
        <span>UPTIME:</span>
        <strong id="stat-uptime" class="text-white font-mono">--</strong>
      </div>
      <div class="hidden md:flex items-center gap-1 text-white/50 text-[10px] font-mono">
        <span id="stat-current-date" class="text-white">--</span>
      </div>
      <button onclick="fetchDashboardData()" class="p-1.5 rounded-lg border border-white/20 hover:border-white text-white/70 hover:text-white transition" title="Refresh Live Data">
        <svg id="refresh-icon" class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"></path>
        </svg>
      </button>
    </div>
    <div class="flex items-center gap-2 text-[10px] font-mono">
      <span id="dashboard-auth-status" class="text-white/50">Not signed in</span>
      <button id="dashboard-logout-button" class="hidden px-2 py-1 rounded border border-white/20 text-white/70 hover:text-white"
        onclick="logoutDashboard()">Sign out</button>
    </div>
  </header>

  <!-- Notification Banner -->
  <div id="code-alert-banner" class="hidden mb-2.5 px-3 py-2 rounded-xl bg-black border border-white/40 text-white text-[11px] flex items-center justify-between flex-shrink-0">
    <div class="flex items-center gap-2 font-mono">
      <span>●</span>
      <span id="code-alert-text">Notification message.</span>
    </div>
    <button onclick="clearCodeError()" class="text-white/60 hover:text-white text-xs">✕</button>
  </div>

  <!-- Main Dashboard Grid Layout -->
  <main class="flex-1 flex flex-col gap-3 overflow-y-auto lg:overflow-hidden min-h-0">
    
    <!-- Top Hero Section: 3D MasterCard Dorm Card + Active Duty Overview -->
    <div class="grid grid-cols-1 lg:grid-cols-12 gap-3 flex-shrink-0">
      
      <!-- 3D MasterCard Interactive Component (Cols 1-6) -->
      <div class="lg:col-span-6 flex items-center justify-center p-1 sm:p-2 card-scene">
        <div id="mastercard" class="mastercard-3d">
          <div id="card-glare" class="card-glare"></div>

          <!-- Card Top: Chip + Contactless + Brand -->
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2 sm:gap-3 flex-shrink-0">
              <div class="emv-chip">
                <div class="chip-line-h"></div>
                <div class="chip-line-v"></div>
                <div class="chip-core"></div>
              </div>
              <svg class="w-4 h-4 sm:w-5 sm:h-5 text-white/60" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M8.5 16.5a5 5 0 010-9" stroke-linecap="round"/>
                <path d="M12 19a8.5 8.5 0 000-14" stroke-linecap="round"/>
                <path d="M15.5 21.5a12 12 0 000-19" stroke-linecap="round"/>
              </svg>
            </div>
            <div class="text-right min-w-0 flex-1">
              <span class="text-[8px] sm:text-[9px] tracking-[0.2em] sm:tracking-[0.25em] font-mono text-white/50 uppercase block">INSPECTOR CARD</span>
              <span id="card-dorm-name" class="text-[11px] sm:text-xs font-bold tracking-wider text-white uppercase break-words leading-tight block">DORM-101</span>
            </div>
          </div>

          <!-- Card Center: Embossed Dorm Code Number -->
          <div class="my-auto py-1 sm:py-2 min-w-0">
            <div class="text-[8px] tracking-[0.2em] text-white/40 uppercase font-mono mb-1">DORM IDENTIFIER</div>
            <div id="card-number-display" class="font-mono text-sm sm:text-xl tracking-[0.11em] sm:tracking-[0.22em] text-white font-extrabold filter drop-shadow break-words leading-snug">
              •••• •••• •••• DORM
            </div>
          </div>

          <!-- Card Bottom: Cleaners, Expiry, MasterCard Emblem -->
          <div class="flex items-end justify-between gap-3">
            <div class="space-y-0.5 min-w-0 flex-1">
              <div class="text-[8px] tracking-[0.2em] text-white/40 uppercase font-mono">CURRENT DUTY</div>
              <div id="card-cleaners-display" class="font-mono text-xs sm:text-sm font-bold text-white tracking-wide sm:tracking-wider uppercase break-words leading-snug">
                LOADING...
              </div>
              <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 pt-0.5 text-[9px] font-mono text-white/60">
                <span>EXP: <strong class="text-white" id="card-expiry-display">FRI 20:00</strong></span>
                <span>STATE: <strong class="text-white" id="card-status-display">ON DUTY</strong></span>
              </div>
            </div>

            <!-- Monochrome MasterCard Logo (Interlocking Circles) -->
            <div class="flex items-center flex-shrink-0">
              <div class="relative flex items-center w-10 h-6 sm:w-12 sm:h-8">
                <div class="w-6 h-6 sm:w-7 sm:h-7 rounded-full bg-white opacity-85 absolute left-0 shadow-sm"></div>
                <div class="w-6 h-6 sm:w-7 sm:h-7 rounded-full border-2 border-white bg-black/60 absolute right-0 backdrop-blur-xs"></div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Active Duty Status Overview (Cols 7-12) -->
      <div class="lg:col-span-6 panel rounded-xl p-3.5 flex flex-col justify-between min-h-0">
        <div>
          <div class="flex items-center justify-between border-b border-white/10 pb-2 mb-2.5">
            <div class="flex items-center gap-2">
              <span class="w-2 h-2 rounded-full bg-white"></span>
              <span class="font-mono uppercase tracking-wider text-[11px] text-white/70">CURRENT DUTY STATUS</span>
            </div>
            <span id="selected-dorm-status-badge" class="px-2.5 py-0.5 rounded border border-white text-[10px] font-mono uppercase font-bold text-white">
              IN PROGRESS
            </span>
          </div>

          <div class="flex items-center justify-between gap-2 mb-2">
            <div>
              <h2 id="selected-dorm-title" class="text-base sm:text-lg font-bold text-white tracking-tight uppercase">--</h2>
              <p id="selected-dorm-week-header" class="text-[11px] text-white/60 font-mono mt-0.5">Week 1 Duty</p>
            </div>
            <div class="text-right">
              <span class="text-[9px] font-mono uppercase tracking-widest text-white/40 block">DEADLINE</span>
              <span class="font-mono font-bold text-xs text-white">Friday 8:00 PM</span>
            </div>
          </div>

          <!-- Cleaners List (1, 2, or 3 Cleaners) -->
          <div id="cleaners-container" class="space-y-1.5 my-2">
            <div class="panel-subtle rounded-lg p-2 text-center text-white/50 text-[10px] font-mono">
              Loading cleaners...
            </div>
          </div>
        </div>

        <!-- Approver & Fine Rate Info -->
        <div class="panel-subtle rounded-lg p-2.5 grid grid-cols-2 gap-2 text-[11px] font-mono">
          <div>
            <span class="text-white/50 block text-[9px] uppercase">APPROVER</span>
            <span id="selected-dorm-approver" class="font-bold text-white">--</span>
          </div>
          <div class="text-right">
            <span class="text-white/50 block text-[9px] uppercase">FINE RATE</span>
            <span id="selected-dorm-fine" class="font-bold text-white">100 ETB total</span>
          </div>
        </div>

        <!-- Inspection Review Banner (Dynamically shown when cleaning reported, submitted, or approved) -->
        <div id="cleaning-review-banner" class="hidden panel-subtle rounded-lg p-2 text-[10px] font-mono border border-white/20 mt-2">
          <div class="flex items-center justify-between">
            <span id="cleaning-review-stars" class="font-bold text-white">⭐⭐⭐⭐⭐</span>
            <span id="cleaning-review-badge" class="px-1.5 py-0.2 rounded bg-white text-black font-bold text-[9px]">APPROVED ✓</span>
          </div>
          <p id="cleaning-review-comment" class="text-white/70 italic text-[10px] mt-1">Inspection passed cleanly!</p>
          <div id="web-review-controls" class="hidden mt-2 border-t border-white/10 pt-2">
            <p id="web-review-status" class="text-white/60 mb-2">Sign in with Telegram to review this photo.</p>
            <button id="web-review-login-button" onclick="openTelegramLogin()"
              class="hidden px-3 py-1.5 rounded border border-white/30 text-white font-bold hover:bg-white/10 mb-2">
              Sign in with Telegram
            </button>
            <div id="web-review-approval" class="hidden space-y-2">
              <img id="web-review-photo" class="max-h-48 w-auto rounded border border-white/20" alt="Submitted cleaning proof">
              <label class="block text-white/60">
                Rating
                <select id="web-review-rating" class="ml-1 bg-black border border-white/30 rounded px-2 py-1 text-white">
                  <option value="5">5 stars</option>
                  <option value="4">4 stars</option>
                  <option value="3">3 stars</option>
                  <option value="2">2 stars</option>
                  <option value="1">1 star</option>
                </select>
              </label>
              <textarea id="web-review-note" maxlength="500" rows="2" placeholder="Optional inspection note"
                class="w-full bg-black border border-white/20 rounded p-2 text-white placeholder:text-white/30"></textarea>
              <button id="web-review-approve-button" onclick="approveFromDashboard()"
                class="px-3 py-1.5 rounded bg-white text-black font-bold hover:bg-neutral-200">
                Approve cleaning
              </button>
            </div>
          </div>
        </div>

      </div>
    </div>

    <!-- Bottom 3 Columns: Schedule, Tsidat Tokens, Fines & History -->
    <div class="flex-1 grid grid-cols-1 md:grid-cols-3 gap-3 min-h-0 overflow-y-auto lg:overflow-hidden">
      
      <!-- Col 1: 4-Week Rotation Schedule -->
      <div class="panel rounded-xl p-3 flex flex-col min-h-0">
        <div class="flex items-center justify-between border-b border-white/10 pb-2 mb-2 flex-shrink-0">
          <div class="flex items-center gap-1.5">
            <span class="font-mono font-bold text-white uppercase tracking-wider text-[10px]">ROTATION SCHEDULE</span>
          </div>
          <span class="text-[10px] font-mono text-white/50">4 WEEKS</span>
        </div>
        <div id="schedule-table" class="space-y-1.5 flex-1 overflow-y-auto pr-0.5">
          <p class="text-white/40 text-center py-4 text-[10px] font-mono">Loading schedule...</p>
        </div>
      </div>

      <!-- Col 2: Tsidat Token Leaderboard -->
      <div class="panel rounded-xl p-3 flex flex-col min-h-0">
        <div class="flex items-center justify-between border-b border-white/10 pb-2 mb-2 flex-shrink-0">
          <div class="flex items-center gap-1.5">
            <span class="font-mono font-bold text-white uppercase tracking-wider text-[10px]">TSIDAT TOKENS</span>
          </div>
          <span class="text-[10px] font-mono text-white/50">RANKINGS</span>
        </div>
        <div id="leaderboard-list" class="space-y-1.5 flex-1 overflow-y-auto pr-0.5">
          <p class="text-white/40 text-center py-4 text-[10px] font-mono">Loading leaderboard...</p>
        </div>
      </div>

      <!-- Col 3: Unpaid Fines & Historical Log -->
      <div class="panel rounded-xl p-3 flex flex-col justify-between min-h-0">
        <div class="flex flex-col min-h-0 flex-1">
          <div class="flex items-center justify-between border-b border-white/10 pb-2 mb-2 flex-shrink-0">
            <div class="flex items-center gap-1.5">
              <span class="font-mono font-bold text-white uppercase tracking-wider text-[10px]">UNPAID FINES</span>
            </div>
            <span id="stat-fines" class="text-[11px] font-mono font-bold text-white">0 ETB</span>
          </div>
          <div id="fines-list" class="space-y-1.5 overflow-y-auto flex-1 pr-0.5">
            <p class="text-white/40 text-center py-2 text-[10px] font-mono">No unpaid fines.</p>
          </div>
        </div>

        <div class="border-t border-white/10 pt-2 flex-shrink-0 space-y-1.5 mt-2">
          <div class="flex items-center justify-between pb-1 border-b border-white/5">
            <span class="font-mono font-bold text-white/70 uppercase text-[9px] tracking-wider">AUDIT HISTORY</span>
            <span class="text-[9px] font-mono text-white/40">PAST WEEKS</span>
          </div>
          <div id="history-list" class="space-y-1 max-h-16 overflow-y-auto pr-0.5">
            <p class="text-white/40 text-center py-1 text-[9px] font-mono">No past records yet.</p>
          </div>

          <div class="panel-subtle rounded-lg p-1.5 flex items-center justify-between text-[10px] font-mono text-white/60">
            <span>MEMBERS: <strong id="stat-members" class="text-white">--</strong></span>
            <span>•</span>
            <span>DORMS: <strong id="stat-dorms" class="text-white">--</strong></span>
          </div>
        </div>
      </div>

    </div>

  </main>

  <!-- Minimal Monochrome Footer -->
  <footer class="mt-2.5 px-3 py-1.5 rounded-xl panel flex items-center justify-between text-[10px] font-mono text-white/50 flex-shrink-0">
    <div>
      DORM INSPECTOR • <span id="footer-domain" class="text-white">inspector.app.aletcloud.com</span>
    </div>
    <div class="flex items-center gap-3">
      <span>AUTO-REFRESH: <strong class="text-white">15s</strong></span>
      <span>PLATFORM: <strong class="text-white">ALETCLOUD</strong></span>
    </div>
  </footer>

  <!-- Live Client-Side Script with 3D Tilt Physics and Seamless Portal Handling -->
  <script>
    let activeDormId = null;
    let currentDormData = null;
    let telegramLoginWidgetLoaded = false;

    // --- 3D MasterCard Tilt Physics ---
    function init3DCard() {
      const card = document.getElementById('mastercard');
      const glare = document.getElementById('card-glare');
      if (!card) return;

      function handleMove(e) {
        const rect = card.getBoundingClientRect();
        const clientX = e.clientX || (e.touches && e.touches[0].clientX);
        const clientY = e.clientY || (e.touches && e.touches[0].clientY);
        if (clientX === undefined || clientY === undefined) return;

        const x = clientX - rect.left;
        const y = clientY - rect.top;
        const centerX = rect.width / 2;
        const centerY = rect.height / 2;

        const rotateX = -((y - centerY) / centerY) * 16;
        const rotateY = ((x - centerX) / centerX) * 16;

        card.style.transform = `perspective(1000px) rotateX(${rotateX.toFixed(2)}deg) rotateY(${rotateY.toFixed(2)}deg) scale3d(1.04, 1.04, 1.04)`;
        
        if (glare) {
          glare.style.opacity = '1';
          glare.style.background = `radial-gradient(circle at ${(x / rect.width * 100).toFixed(1)}% ${(y / rect.height * 100).toFixed(1)}%, rgba(255, 255, 255, 0.22) 0%, transparent 65%)`;
        }
      }

      function handleLeave() {
        card.style.transform = 'perspective(1000px) rotateX(0deg) rotateY(0deg) scale3d(1, 1, 1)';
        if (glare) glare.style.opacity = '0';
      }

      card.addEventListener('mousemove', handleMove);
      card.addEventListener('mouseleave', handleLeave);
      card.addEventListener('touchmove', handleMove, { passive: true });
      card.addEventListener('touchend', handleLeave);
    }

    // --- Portal Modal (Code Entrance) ---
    let userOpenedModal = false;
    let portalEntryRequested = (() => {
      try {
        const p = new URLSearchParams(window.location.search);
        return (p.has('portal') || p.has('enter')) && !(p.get('code') || p.get('dorm') || '').trim();
      } catch (e) {
        return false;
      }
    })();

    function openPortalModal(fromUserClick = false, clearInput = false) {
      if (fromUserClick) userOpenedModal = true;
      const modal = document.getElementById('code-portal-modal');
      const closeBtn = document.getElementById('portal-close-btn');
      const input = document.getElementById('portal-code-input');
      const err = document.getElementById('portal-error-text');
      if (modal) {
        modal.classList.remove('hidden');
        if (closeBtn) {
          closeBtn.classList.remove('hidden');
        }
        if (clearInput && err) err.classList.add('hidden');
        if (input) {
          input.value = clearInput
            ? ''
            : (pendingDormCode || (currentDormData ? currentDormData.dorm_code : (localStorage.getItem('saved_dorm_code') || '')));
          if (!pendingDormCode) setTimeout(() => input.focus(), 150);
        }
      }
    }

    function closePortalModal() {
      userOpenedModal = false;
      const modal = document.getElementById('code-portal-modal');
      if (modal) modal.classList.add('hidden');
    }

    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        closePortalModal();
      }
    });

    const portalBackdrop = document.getElementById('code-portal-modal');
    if (portalBackdrop) {
      portalBackdrop.addEventListener('click', (e) => {
        if (e.target === portalBackdrop) {
          closePortalModal();
        }
      });
    }

    async function submitPortalCode() {
      const input = document.getElementById('portal-code-input');
      const btn = document.getElementById('portal-submit-btn');
      const err = document.getElementById('portal-error-text');
      const code = (input ? input.value : '').replace(/[`'"#]/g, '').trim().toUpperCase();

      if (!code) {
        if (err) {
          err.innerText = "Please enter your dorm code (check /code in Telegram).";
          err.classList.remove('hidden');
        }
        return;
      }

      if (btn) {
        btn.disabled = true;
        btn.innerText = "VERIFYING...";
      }
      if (err) err.classList.add('hidden');

      try {
        const success = await loadDormByCode(code);
        if (success) {
          portalEntryRequested = false;
          closePortalModal();
        } else {
          if (pendingDormCode) {
            if (err) err.classList.add('hidden');
            openTelegramLogin();
          } else if (err) {
            err.innerText = dormLoadErrorMessage(code);
            err.classList.remove('hidden');
          }
        }
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.innerText = "VIEW DASHBOARD →";
        }
      }
    }

    function dormLoadErrorMessage(code) {
      if (lastDormLoadStatus === 403) {
        return 'Sign in with a Telegram account that belongs to this dorm.';
      }
      if (lastDormLoadStatus === 404) {
        return `Dorm code '${code}' was not found. Please verify with /code in Telegram.`;
      }
      return 'The dashboard could not be loaded. Please try again shortly.';
    }

    function openTelegramLogin() {
      const authControls = document.getElementById('portal-auth-controls');
      const authStatus = document.getElementById('portal-auth-status');
      if (authControls) authControls.classList.remove('hidden');
      if (authStatus) authStatus.innerText = 'Sign in with Telegram to access this dorm.';
      openPortalModal(true);
      ensureTelegramLoginWidget();
    }

    // --- Banner Notifications ---
    function showCodeError(msg) {
      const banner = document.getElementById('code-alert-banner');
      const text = document.getElementById('code-alert-text');
      if (banner && text) {
        text.innerText = msg;
        banner.classList.remove('hidden');
      }
    }

    function clearCodeError() {
      const banner = document.getElementById('code-alert-banner');
      if (banner) banner.classList.add('hidden');
    }

    function copyDormCode() {
      const code = (currentDormData && currentDormData.dorm_code)
        ? currentDormData.dorm_code
        : (document.getElementById('active-dorm-code-display') ? document.getElementById('active-dorm-code-display').innerText.trim() : '');
      if (!code || code === '--') return;
      const shareUrl = `${window.location.origin}/?code=${encodeURIComponent(code)}`;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(shareUrl).then(() => {
          const badge = document.getElementById('selected-dorm-code-badge');
          if (badge) {
            badge.innerText = "COPIED! ✓";
            setTimeout(() => { badge.innerText = "COPY 📋"; }, 1500);
          }
        });
      }
    }

    // --- Real-Time SSE Subscription ---
    let dormEventSource = null;
    let subscribedDormCode = null;
    let isFetchingDashboard = false;
    let pendingDormCode = null;
    let lastDormLoadStatus = 0;

    function subscribeDormEvents(dormCode) {
      const cleanCode = (dormCode || '').trim().toUpperCase();
      if (!cleanCode || typeof EventSource === 'undefined') return;
      if (subscribedDormCode === cleanCode && dormEventSource && dormEventSource.readyState !== EventSource.CLOSED) {
        return;
      }
      if (dormEventSource) {
        try { dormEventSource.close(); } catch (e) {}
        dormEventSource = null;
      }
      subscribedDormCode = cleanCode;
      try {
        dormEventSource = new EventSource(`/api/dorms/code/${encodeURIComponent(cleanCode)}/events`);
        dormEventSource.addEventListener('dorm_updated', () => {
          fetchDashboardData();
        });
      } catch (e) {
        console.warn('SSE unavailable, using live polling fallback:', e);
      }
    }

    // --- Load Default Dorm ---
    async function loadDefaultDorm() {
      try {
        clearCodeError();
        const res = await fetch('/api/dorms/default', { cache: 'no-store' });
        if (!res.ok) return false;
        const data = await res.json();
        currentDormData = data;
        activeDormId = data.dorm_id;
        if (data.dorm_code) {
          localStorage.setItem('saved_dorm_code', data.dorm_code);
          subscribeDormEvents(data.dorm_code);
        }
        applyDormDetails(data);
        return true;
      } catch (e) {
        console.error("loadDefaultDorm error:", e);
        return false;
      }
    }

    // --- Load Dorm by Code ---
    async function loadDormByCode(code) {
      const cleanCode = (code || '').replace(/[`'"#]/g, '').trim().toUpperCase();
      if (!cleanCode) return false;

      try {
        clearCodeError();
        const res = await fetch(`/api/dorms/code/${encodeURIComponent(cleanCode)}`, { cache: 'no-store' });
        if (!res.ok) {
          lastDormLoadStatus = res.status;
          if (res.status === 401) pendingDormCode = cleanCode;
          else pendingDormCode = null;
          return false;
        }

        const data = await res.json();
        lastDormLoadStatus = 200;
        pendingDormCode = null;
        currentDormData = data;
        activeDormId = data.dorm_id;
        localStorage.setItem('saved_dorm_code', data.dorm_code);
        subscribeDormEvents(data.dorm_code);

        try {
          const url = new URL(window.location);
          url.searchParams.delete('portal');
          url.searchParams.delete('enter');
          url.searchParams.set('code', data.dorm_code);
          window.history.replaceState({}, '', url);
        } catch (ue) {}

        applyDormDetails(data);
        return true;
      } catch (e) {
        lastDormLoadStatus = 0;
        console.error("loadDormByCode error:", e);
        return false;
      }
    }

    // --- Apply Dorm Details into DOM ---
    function applyDormDetails(data) {
      currentDormData = data;
      document.getElementById('selected-dorm-title').innerText = data.dorm_name;
      const activeCodeEl = document.getElementById('active-dorm-code-display');
      if (activeCodeEl) activeCodeEl.innerText = data.dorm_code;

      // Update 3D MasterCard display
      const cardName = document.getElementById('card-dorm-name');
      if (cardName) cardName.innerText = data.dorm_name;

      const cardNum = document.getElementById('card-number-display');
      if (cardNum) cardNum.innerText = `•••• •••• •••• ${data.dorm_code}`;

      const curWeek = data.current_week || {};
      const teamSize = data.cleaners_per_week || 2;
      const fineTotal = data.fine_amount || 100;
      const fineEach = Math.floor(fineTotal / teamSize);
      const fineRemainder = fineTotal % teamSize;

      document.getElementById('selected-dorm-fine').innerText = teamSize === 1
        ? `${fineTotal} ETB`
        : (fineRemainder
          ? `${fineTotal} ETB total (${fineEach}-${fineEach + 1} each)`
          : `${fineTotal} ETB (${fineEach} each)`);
      document.getElementById('selected-dorm-approver').innerText = (curWeek && curWeek.approver) ? curWeek.approver : 'Not assigned';

      const isCompleted = curWeek.status_code === 'completed' || curWeek.final_status === 'completed' || curWeek.photo_status === 'approved';
      const isFined = curWeek.status_code === 'fined' || curWeek.final_status === 'fined';
      const isSubmitted = !isCompleted && (curWeek.status_code === 'submitted' || curWeek.photo_status === 'submitted');
      const isDoneReported = !isCompleted && !isSubmitted && (curWeek.status_code === 'done_reported' || curWeek.done_reported);
      const cleanedAt = curWeek.cleaned_at_display || '';
      const cleanedAtSuffix = cleanedAt ? ` • ${cleanedAt}` : '';

      // Cycle/Week header & badge
      const unitTitle = (data.cycle_interval_weeks || 1) > 1 ? 'Cycle' : 'Week';
      document.getElementById('selected-dorm-week-header').innerText = `${unitTitle} ${curWeek.week_number || 1} Duty • ${curWeek.duty_state || 'In Progress'}`;

      const badge = document.getElementById('selected-dorm-status-badge');
      if (badge) {
        if (isCompleted) {
          const stars = curWeek.rating ? ` (${curWeek.rating}★)` : '';
          badge.innerText = `APPROVED${stars}${cleanedAtSuffix} ✓`;
          badge.className = 'px-2.5 py-0.5 rounded border border-white bg-white text-black text-[10px] font-mono uppercase font-bold';
        } else if (isFined) {
          badge.innerText = 'MISSED DEADLINE (FINED) ⚠️';
          badge.className = 'px-2.5 py-0.5 rounded border border-red-500 bg-red-500/20 text-red-400 text-[10px] font-mono uppercase font-bold';
        } else if (isSubmitted) {
          badge.innerText = `CLEANED${cleanedAtSuffix} • REVIEW PENDING ⏳`;
          badge.className = 'px-2.5 py-0.5 rounded border border-white/60 text-[10px] font-mono uppercase font-bold text-white';
        } else if (isDoneReported) {
          badge.innerText = `CLEANED${cleanedAtSuffix} (AWAITING PHOTO)`;
          badge.className = 'px-2.5 py-0.5 rounded border border-white/40 text-[10px] font-mono uppercase font-bold text-white/80';
        } else {
          badge.innerText = (curWeek.duty_state || 'IN PROGRESS').toUpperCase();
          badge.className = 'px-2.5 py-0.5 rounded border border-white text-[10px] font-mono uppercase font-bold text-white';
        }
      }

      // Card Status & Expiry
      const cardStatus = document.getElementById('card-status-display');
      if (cardStatus) {
        if (isCompleted) {
          cardStatus.innerText = `CLEANED${cleanedAtSuffix} & APPROVED ✓`;
        } else if (isFined) {
          cardStatus.innerText = 'FINED ⚠️ (UNPAID)';
        } else if (isSubmitted) {
          cardStatus.innerText = `CLEANED${cleanedAtSuffix} • REVIEW PENDING`;
        } else if (isDoneReported) {
          cardStatus.innerText = 'PHOTO AWAITED';
        } else {
          cardStatus.innerText = (curWeek.duty_state || 'ON DUTY').toUpperCase();
        }
      }

      // Cleaners (1, 2, or 3 cleaners)
      const cleaners = (curWeek.cleaners && curWeek.cleaners.length > 0)
        ? curWeek.cleaners
        : [curWeek.cleaner1, curWeek.cleaner2, curWeek.cleaner3].filter(Boolean);

      const cardCleaners = document.getElementById('card-cleaners-display');
      if (cardCleaners) {
        cardCleaners.innerText = cleaners.length > 0 ? cleaners.join(' & ') : 'UNASSIGNED';
      }

      const cleanersEl = document.getElementById('cleaners-container');
      if (cleanersEl) {
        if (cleaners.length === 0) {
          cleanersEl.innerHTML = `<div class="panel-subtle rounded-lg p-2 text-center text-white/50 text-[10px] font-mono">No cleaners assigned yet</div>`;
        } else {
          let cleanerTag = 'ON DUTY';
          let tagClass = 'text-white/80 font-mono font-semibold';
          if (isCompleted) {
            cleanerTag = 'CLEANED ✓';
            tagClass = 'text-white font-mono font-bold bg-white/10 px-1.5 py-0.5 rounded border border-white/40';
          } else if (isFined) {
            cleanerTag = 'FINED ⚠️';
            tagClass = 'text-red-400 font-mono font-bold bg-red-500/10 px-1.5 py-0.5 rounded border border-red-500/30';
          } else if (isSubmitted) {
            cleanerTag = 'PHOTO SENT ⏳';
            tagClass = 'text-white/70 font-mono font-medium';
          } else if (isDoneReported) {
            cleanerTag = 'DONE REPORTED';
            tagClass = 'text-white/70 font-mono font-medium';
          }

          cleanersEl.innerHTML = cleaners.map((cName, idx) => `
            <div class="panel-subtle rounded-lg p-2 flex items-center justify-between">
              <div class="flex items-center gap-2">
                <span class="w-5 h-5 rounded border border-white/30 text-white font-mono font-bold flex items-center justify-center text-[10px] bg-white/5">${idx + 1}</span>
                <div>
                  <p class="text-[9px] text-white/40 uppercase font-mono">Cleaner ${idx + 1}</p>
                  <p class="font-bold text-white text-xs">${cName || 'No cleaner assigned'}</p>
                </div>
              </div>
              <span class="text-[10px] ${tagClass}">${cleanerTag}</span>
            </div>
          `).join('');
        }
      }

      // Review banner
      const reviewBanner = document.getElementById('cleaning-review-banner');
      const reviewStars = document.getElementById('cleaning-review-stars');
      const reviewBadge = document.getElementById('cleaning-review-badge');
      const reviewComment = document.getElementById('cleaning-review-comment');
      if (reviewBanner) {
        if (isCompleted) {
          const starsCount = curWeek.rating || 5;
          const starsStr = '⭐'.repeat(starsCount) + ` (${starsCount}/5 Stars)`;
          if (reviewStars) reviewStars.innerText = starsStr;
          if (reviewBadge) {
            reviewBadge.innerText = 'APPROVED ✓';
            reviewBadge.className = 'px-1.5 py-0.5 rounded bg-white text-black font-bold text-[9px]';
          }
          if (reviewComment) {
            const review = curWeek.review_text ? `"${curWeek.review_text}"` : 'Inspection passed cleanly!';
            const bonus = curWeek.early_bonus ? ` +${curWeek.early_bonus} early-cleaning bonus tokens.` : '';
            reviewComment.innerText = `${review} Cleaned at ${cleanedAt || 'time not recorded'}.${bonus}`;
          }
          reviewBanner.classList.remove('hidden');
        } else if (isFined) {
          if (reviewStars) reviewStars.innerText = '⚠️ DEADLINE MISSED';
          if (reviewBadge) {
            reviewBadge.innerText = 'FINED ⚠️';
            reviewBadge.className = 'px-1.5 py-0.5 rounded bg-red-500/20 text-red-400 border border-red-500/40 font-mono font-bold text-[9px]';
          }
          if (reviewComment) {
            reviewComment.innerText = `Duty was not completed by Friday 8:00 PM. ${fineTotal} ETB total was split among ${teamSize} cleaners.`;
          }
          reviewBanner.classList.remove('hidden');
        } else if (isSubmitted) {
          if (reviewStars) reviewStars.innerText = '📸 PHOTO SUBMITTED';
          if (reviewBadge) {
            reviewBadge.innerText = 'PENDING REVIEW ⏳';
            reviewBadge.className = 'px-1.5 py-0.5 rounded border border-white/40 text-white font-mono text-[9px]';
          }
          if (reviewComment) {
            reviewComment.innerText = `Cleaned at ${cleanedAt || 'time not recorded'}. Photo submitted; waiting for ${curWeek.approver || 'approver'} to review.`;
          }
          reviewBanner.classList.remove('hidden');
        } else if (isDoneReported) {
          if (reviewStars) reviewStars.innerText = '🧹 CLEANING REPORTED';
          if (reviewBadge) {
            reviewBadge.innerText = 'PHOTO AWAITED 📷';
            reviewBadge.className = 'px-1.5 py-0.5 rounded border border-white/40 text-white font-mono text-[9px]';
          }
          if (reviewComment) {
            reviewComment.innerText = `Cleaners marked cleaning done at ${cleanedAt || 'time not recorded'}. Photo awaited.`;
          }
          reviewBanner.classList.remove('hidden');
        } else {
          reviewBanner.classList.add('hidden');
        }
      }

      // Render schedule, leaderboard, fines, history
      renderSchedule(data.schedule, isCompleted, isFined);
      renderLeaderboard(data.leaderboard);
      renderFines(data.fines);
      renderHistory(data.history);
      refreshWebReviewControls(data);
    }

    async function refreshDashboardAuthStatus() {
      const status = document.getElementById('dashboard-auth-status');
      const logout = document.getElementById('dashboard-logout-button');
      if (!status || !logout) return;
      try {
        const response = await fetch('/api/auth/me', { credentials: 'same-origin' });
        const data = await response.json();
        if (data.authenticated) {
          status.innerText = `Signed in · ${data.user_id}`;
          logout.classList.remove('hidden');
        } else {
          status.innerText = 'Not signed in';
          logout.classList.add('hidden');
        }
      } catch (error) {
        status.innerText = 'Sign-in unavailable';
      }
    }

    async function ensureTelegramLoginWidget() {
      if (telegramLoginWidgetLoaded) return;
      const container = document.getElementById('telegram-login-container');
      const status = document.getElementById('portal-auth-status');
      if (!container) return;
      try {
        const response = await fetch('/api/auth/config');
        const data = await response.json();
        const username = (data.bot_username || '').replace(/^@/, '');
        if (!username) {
          if (status) status.innerText = 'Telegram login is not configured for this bot.';
          return;
        }
        const script = document.createElement('script');
        script.async = true;
        script.src = 'https://telegram.org/js/telegram-widget.js?22';
        script.setAttribute('data-telegram-login', username);
        script.setAttribute('data-size', 'medium');
        script.setAttribute('data-userpic', 'false');
        script.setAttribute('data-onauth', 'onTelegramAuth(user)');
        container.appendChild(script);
        telegramLoginWidgetLoaded = true;
      } catch (error) {
        if (status) status.innerText = 'Could not load Telegram sign-in.';
      }
    }

    async function onTelegramAuth(user) {
      const status = document.getElementById('web-review-status');
      try {
        const response = await fetch('/api/auth/telegram', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(user)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Telegram sign-in failed.');
        if (status) status.innerText = 'Signed in. Checking review permissions...';
        await refreshDashboardAuthStatus();
        if (currentDormData) await refreshWebReviewControls(currentDormData);
        if (pendingDormCode) {
          const code = pendingDormCode;
          const loaded = await loadDormByCode(code);
          if (loaded) {
            closePortalModal();
          } else {
            const status = document.getElementById('portal-auth-status');
            if (status) status.innerText = dormLoadErrorMessage(code);
          }
        } else if (currentDormData) {
          closePortalModal();
        }
      } catch (error) {
        if (status) status.innerText = error.message || 'Telegram sign-in failed.';
      }
    }

    async function logoutDashboard() {
      try {
        await fetch('/api/auth/logout', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: '{}'
        });
      } finally {
        await refreshDashboardAuthStatus();
        if (currentDormData) await refreshWebReviewControls(currentDormData);
      }
    }

    async function refreshWebReviewControls(data) {
      const controls = document.getElementById('web-review-controls');
      const login = document.getElementById('web-review-login-button');
      const approval = document.getElementById('web-review-approval');
      const status = document.getElementById('web-review-status');
      const photo = document.getElementById('web-review-photo');
      const currentWeek = data && data.current_week;
      const isSubmitted = currentWeek && currentWeek.photo_status === 'submitted';
      if (!controls) return;
      if (!isSubmitted) {
        controls.classList.add('hidden');
        return;
      }
      controls.classList.remove('hidden');
      try {
        const response = await fetch(
          `/api/dorms/code/${encodeURIComponent(data.dorm_code)}/review`,
          { credentials: 'same-origin', cache: 'no-store' }
        );
        const review = await response.json();
        if (!review.authenticated) {
          if (status) status.innerText = 'Sign in with Telegram to review this photo.';
          if (login) login.classList.remove('hidden');
          if (approval) approval.classList.add('hidden');
        } else if (!review.can_approve) {
          if (status) status.innerText = 'Only this week’s approver or dorm admin can review the photo.';
          if (login) login.classList.add('hidden');
          if (approval) approval.classList.add('hidden');
        } else {
          if (status) status.innerText = 'Review the submitted proof, choose a rating, and approve.';
          if (login) login.classList.add('hidden');
          if (approval) approval.classList.remove('hidden');
          if (photo) photo.src = `${review.photo_url}&refresh=${Date.now()}`;
        }
      } catch (error) {
        if (status) status.innerText = 'Could not load the review controls.';
      }
    }

    async function approveFromDashboard() {
      if (!currentDormData || !currentDormData.current_week) return;
      const button = document.getElementById('web-review-approve-button');
      const status = document.getElementById('web-review-status');
      const rating = Number(document.getElementById('web-review-rating').value);
      const reviewText = document.getElementById('web-review-note').value.trim();
      button.disabled = true;
      try {
        const response = await fetch(
          `/api/dorms/code/${encodeURIComponent(currentDormData.dorm_code)}/approve`,
          {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              week_start: currentDormData.current_week.week_start,
              rating,
              review_text: reviewText || null
            })
          }
        );
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Approval failed.');
        if (status) {
          const teamCount = (currentDormData.current_week && Array.isArray(currentDormData.current_week.cleaners) && currentDormData.current_week.cleaners.length)
            || currentDormData.cleaners_per_week
            || 2;
          status.innerText = teamCount === 1
            ? `Approved at ${result.rating} stars. Cleaner received +${result.tokens_each} tokens.`
            : `Approved at ${result.rating} stars. Cleaners received +${result.tokens_each} tokens each.`;
        }
        await fetchDashboardData();
      } catch (error) {
        if (status) status.innerText = error.message || 'Approval failed.';
      } finally {
        button.disabled = false;
      }
    }

    function renderSchedule(schedule, isCompleted, isFined) {
      const el = document.getElementById('schedule-table');
      if (!schedule || schedule.length === 0) {
        el.innerHTML = `<p class="text-white/40 text-center py-4 text-[10px] font-mono">No upcoming rotation scheduled.</p>`;
        return;
      }

      el.innerHTML = schedule.map(w => {
        const isCur = w.is_current;
        const border = isCur ? 'border-white bg-white/10 font-bold' : 'panel-subtle';
        let tag = '';
        if (isCur) {
          if (isCompleted) {
            tag = '<span class="text-[9px] font-mono font-bold px-1.5 py-0.2 rounded bg-white text-black">CLEANED ✓</span>';
          } else if (isFined) {
            tag = '<span class="text-[9px] font-mono font-bold px-1.5 py-0.2 rounded bg-red-500/20 text-red-400 border border-red-500/40">FINED ⚠️</span>';
          } else {
            tag = '<span class="text-[9px] font-mono font-bold px-1.5 py-0.2 rounded bg-white text-black">CURRENT</span>';
          }
        }
        const namesDisp = w.cleaners_display || [w.cleaner1, w.cleaner2, w.cleaner3].filter(Boolean).join(' & ');

        return `
          <div class="p-2 rounded-lg border flex items-center justify-between text-[11px] ${border}">
            <div class="flex items-center gap-2">
              <span class="font-mono text-white">W${w.week_number}</span>
              <span class="text-white/50 text-[10px] font-mono">${w.monday}</span>
              ${tag}
            </div>
            <div class="font-mono text-white text-right truncate max-w-[160px]">
              <span>${namesDisp}</span>
            </div>
          </div>
        `;
      }).join('');
    }

    function renderLeaderboard(board) {
      const el = document.getElementById('leaderboard-list');
      if (!board || board.length === 0) {
        el.innerHTML = `<p class="text-white/40 text-center py-4 text-[10px] font-mono">No Tsidat tokens awarded yet.</p>`;
        return;
      }

      el.innerHTML = board.map((item, idx) => {
        const medal = idx === 0 ? '👑' : `#${idx + 1}`;
        return `
          <div class="p-2 rounded-lg panel-subtle flex items-center justify-between text-[11px]">
            <div class="flex items-center gap-2">
              <span class="font-mono text-white/50 text-[10px] w-5">${medal}</span>
              <span class="font-medium text-white">${item.name}</span>
            </div>
            <span class="font-mono font-bold text-white">${item.tsidat_balance} <span class="text-[9px] text-white/50 font-normal">pts</span></span>
          </div>
        `;
      }).join('');
    }

    function renderFines(fines) {
      const el = document.getElementById('fines-list');
      if (!fines || fines.length === 0) {
        el.innerHTML = `<div class="p-2 rounded-lg panel-subtle text-center text-white/70 text-[10px] font-mono">✓ 0 Unpaid Fines. All Clean.</div>`;
        return;
      }

      el.innerHTML = fines.map(f => `
        <div class="p-2 rounded-lg panel-subtle flex items-center justify-between text-[11px]">
          <span class="font-medium text-white">${f.user_name}</span>
          <span class="font-mono font-bold text-white">${f.total_unpaid} ETB</span>
        </div>
      `).join('');
    }

    function renderHistory(hist) {
      const el = document.getElementById('history-list');
      if (!hist || hist.length === 0) {
        el.innerHTML = `<p class="text-white/40 text-center py-1 text-[9px] font-mono">No past weeks recorded yet.</p>`;
        return;
      }

      el.innerHTML = hist.map(h => {
        const statusText = h.final_status === 'completed'
          ? `CLEANED ${h.rating ? '★' + h.rating : ''}`
          : (h.final_status === 'fined' ? 'FINED ⚠️' : 'PENDING');
        const statusClass = h.final_status === 'fined' ? 'text-red-400 font-bold' : 'text-white font-bold';

        const cleanersDisp = h.cleaners_display || [h.cleaner1, h.cleaner2, h.cleaner3].filter(Boolean).join(' & ');
        return `
          <div class="p-1 rounded panel-subtle flex items-center justify-between text-[9px] font-mono">
            <span class="text-white/80">W${h.week_number}: ${cleanersDisp}</span>
            <span class="${statusClass}">${statusText}</span>
          </div>
        `;
      }).join('');
    }

    // --- Master Dashboard Data Fetcher ---
    async function fetchDashboardData() {
      if (isFetchingDashboard) return;
      isFetchingDashboard = true;
      const refreshIcon = document.getElementById('refresh-icon');
      if (refreshIcon) refreshIcon.classList.add('animate-spin');
      await refreshDashboardAuthStatus();

      if (window.location && window.location.host) {
        const hDom = document.getElementById('header-domain');
        const fDom = document.getElementById('footer-domain');
        if (hDom) hDom.innerText = window.location.host;
        if (fDom) fDom.innerText = window.location.host;
      }

      try {
        // Fetch platform system telemetry
        const sysRes = await fetch('/api/status', { cache: 'no-store' });
        if (sysRes.ok) {
          const sys = await sysRes.json();
          document.getElementById('stat-dorms').innerText = sys.stats.active_dorms_count;
          document.getElementById('stat-members').innerText = sys.stats.total_members_count;
          document.getElementById('stat-uptime').innerText = sys.uptime;
          const dateEl = document.getElementById('stat-current-date');
          if (dateEl) dateEl.innerText = sys.current_date;
          document.getElementById('stat-fines').innerText = `${sys.stats.total_unpaid_fines_etb} ETB`;
        }

        // Determine target dorm code from URL query parameters
        const urlParams = new URLSearchParams(window.location.search);
        const urlCode = (urlParams.get('code') || urlParams.get('dorm') || '').trim();

        if (urlCode) {
          // Opened via Telegram bot "Open Dashboard" button: directly load into the dorm's dashboard!
          const loaded = await loadDormByCode(urlCode);
          if (loaded) {
            if (!userOpenedModal) closePortalModal();
          } else if (pendingDormCode) {
            openTelegramLogin();
          } else {
            // Never leak another dorm or default dorm when a specific dorm code is invalid
            openPortalModal();
            const err = document.getElementById('portal-error-text');
            if (err) {
              err.innerText = dormLoadErrorMessage(urlCode);
              err.classList.remove('hidden');
            }
          }
        } else if (portalEntryRequested) {
          // Arrived via "Open Dorm Portal": show a clean code insertion gate without auto-loading cached dorm
          const portalModal = document.getElementById('code-portal-modal');
          const modalOpen = portalModal && !portalModal.classList.contains('hidden');
          if (!modalOpen) openPortalModal(true, true);
        } else {
          // Direct visit without ?code= in URL:
          // Only auto-restore the user's previously entered dorm code from localStorage.
          const savedCode = localStorage.getItem('saved_dorm_code');
          let loaded = false;
          if (savedCode) {
            loaded = await loadDormByCode(savedCode);
            if (!loaded && !pendingDormCode) localStorage.removeItem('saved_dorm_code');
          }
          if (loaded) {
            if (!userOpenedModal) closePortalModal();
          } else if (pendingDormCode) {
            openTelegramLogin();
          } else {
            openPortalModal();
          }
        }
      } catch (err) {
        console.error("Dashboard refresh error:", err);
      } finally {
        isFetchingDashboard = false;
        if (refreshIcon) refreshIcon.classList.remove('animate-spin');
      }
    }

    // Initialize on load
    init3DCard();
    fetchDashboardData();
    setInterval(fetchDashboardData, 5000);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') fetchDashboardData();
    });
    window.addEventListener('focus', () => {
      fetchDashboardData();
    });
  </script>
</body>
</html>
"""

PUBLIC_STATUS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Dorm Inspector Bot • Status</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      background: #050505;
      color: #f5f5f5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
    }
    .wrap {
      width: 100%;
      max-width: 680px;
    }
    .header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
    }
    .title {
      font-size: 20px;
      font-weight: 700;
      margin: 0;
      letter-spacing: -0.01em;
    }
    .sub {
      margin: 4px 0 0;
      font-size: 13px;
      color: #9ca3af;
    }
    .actions {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 11px;
      border-radius: 999px;
      border: 1px solid rgba(34, 197, 94, 0.35);
      background: rgba(34, 197, 94, 0.12);
      color: #4ade80;
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #4ade80;
    }
    .btn {
      background: #141414;
      color: #e5e5e5;
      border: 1px solid rgba(255, 255, 255, 0.18);
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 12px;
      cursor: pointer;
    }
    .btn:hover { border-color: rgba(255, 255, 255, 0.4); }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
    }
    .card {
      background: #0e0e0e;
      border: 1px solid rgba(255, 255, 255, 0.14);
      border-radius: 12px;
      padding: 16px 18px;
    }
    .label {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: #9ca3af;
      margin-bottom: 8px;
    }
    .value {
      font-size: 26px;
      font-weight: 700;
      line-height: 1.15;
    }
    .meta {
      margin-top: 8px;
      font-size: 12px;
      color: #a3a3a3;
      line-height: 1.45;
    }
    .badge-ok { color: #4ade80; }
    .badge-off { color: #f87171; }
    .footer {
      margin-top: 16px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 8px;
      font-size: 12px;
      color: #737373;
    }
    a {
      color: #d4d4d4;
      text-decoration: none;
    }
    a:hover { text-decoration: underline; }
  </style>
</head>
<body>
  <main class="wrap">
    <div class="header">
      <div>
        <h1 class="title">Dorm Inspector Bot Status</h1>
        <p class="sub" id="status-date">Public overview — no private dorm data shown</p>
      </div>
      <div class="actions">
        <span class="pill"><span class="dot"></span><span id="bot-state">ONLINE</span></span>
        <button class="btn" onclick="loadBotStatus()">Refresh</button>
      </div>
    </div>

    <div class="grid">
      <section class="card">
        <div class="label">Bot &amp; Database</div>
        <div class="value" id="bot-uptime">--</div>
        <div class="meta" id="db-meta">Database: --</div>
      </section>

      <section class="card">
        <div class="label">Registered Dorms</div>
        <div class="value" id="dorms-count">--</div>
        <div class="meta" id="dorms-meta">-- active · -- in setup</div>
      </section>

      <section class="card">
        <div class="label">Members</div>
        <div class="value" id="members-count">--</div>
        <div class="meta" id="members-meta">-- connected via DM</div>
      </section>

      <section class="card">
        <div class="label">AI Assistant</div>
        <div class="value" id="ai-state">--</div>
        <div class="meta" id="ai-meta">--</div>
      </section>
    </div>

    <div class="footer">
      <span id="last-updated">Updating...</span>
      <a href="/?portal=1">← Open Dorm Portal</a>
    </div>
  </main>

  <script>
    async function loadBotStatus() {
      try {
        const res = await fetch('/api/bot-status', { cache: 'no-store' });
        if (!res.ok) throw new Error('Status unavailable');
        const data = await res.json();

        document.getElementById('bot-state').innerText = (data.status || 'online').toUpperCase();
        document.getElementById('bot-uptime').innerText = data.uptime || '--';
        document.getElementById('status-date').innerText = data.current_date
          ? `${data.current_date} · Public non-private overview`
          : 'Public overview';

        const db = data.database || {};
        document.getElementById('db-meta').innerText = `${db.engine || 'Database'}: ${db.status || 'connected'}`;

        const counts = data.counts || {};
        document.getElementById('dorms-count').innerText = counts.registered_dorms ?? 0;
        document.getElementById('dorms-meta').innerText =
          `${counts.active_dorms ?? 0} active · ${counts.setup_dorms ?? 0} in setup`;

        document.getElementById('members-count').innerText = counts.members ?? 0;
        document.getElementById('members-meta').innerText =
          `${counts.connected_members ?? 0} connected via bot DM`;

        const ai = data.ai || {};
        const aiEl = document.getElementById('ai-state');
        if (ai.configured) {
          aiEl.innerText = 'SET';
          aiEl.className = 'value badge-ok';
        } else {
          aiEl.innerText = 'NOT SET';
          aiEl.className = 'value badge-off';
        }
        const serverPart = ai.server_ai_set ? 'Server AI: Set' : 'Server AI: Not set';
        const dormCount = ai.dorm_ai_count ?? 0;
        document.getElementById('ai-meta').innerText =
          `${serverPart} · Dorm AI keys: ${dormCount}`;

        document.getElementById('last-updated').innerText =
          `Last checked: ${new Date().toLocaleTimeString()}`;
      } catch (err) {
        document.getElementById('bot-state').innerText = 'OFFLINE';
        document.getElementById('last-updated').innerText = 'Could not reach bot status endpoint.';
      }
    }

    loadBotStatus();
    setInterval(loadBotStatus, 15000);
  </script>
</body>
</html>
"""

ADMIN_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Dorm Inspector · Admin Console</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: #09090b;
      color: #f4f4f5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      min-height: 100vh;
      padding: 24px 16px 40px;
    }
    .wrap {
      width: 100%;
      max-width: 1120px;
      margin: 0 auto;
    }
    .header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 20px;
    }
    .title {
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .sub {
      color: #a1a1aa;
      font-size: 13px;
      margin-top: 3px;
    }
    .actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: #141417;
      border: 1px solid #27272a;
      border-radius: 999px;
      padding: 5px 11px;
      font-size: 12px;
      font-weight: 600;
      color: #d4d4d8;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #4ade80;
    }
    .btn {
      background: #18181b;
      color: #e4e4e7;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
    }
    .btn:hover { background: #27272a; }
    .btn-primary {
      background: #f4f4f5;
      color: #09090b;
      border-color: #f4f4f5;
    }
    .btn-primary:hover { background: #e4e4e7; }
    .btn-xs {
      padding: 4px 8px;
      font-size: 11px;
      border-radius: 6px;
      background: #18181b;
    }
    .btn-danger {
      color: #fca5a5;
      border-color: rgba(248, 113, 113, 0.28);
    }
    .btn-danger:hover {
      background: rgba(248, 113, 113, 0.12);
      border-color: rgba(248, 113, 113, 0.5);
    }
    .row-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .view-tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .view-tab {
      background: #111114;
      color: #a1a1aa;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .view-tab.active {
      background: #f4f4f5;
      color: #09090b;
      border-color: #f4f4f5;
    }
    .subbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 12px;
    }
    .toast {
      margin-bottom: 14px;
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 12.5px;
      border: 1px solid #27272a;
      background: #141417;
      color: #e4e4e7;
    }
    .toast.ok {
      border-color: rgba(74, 222, 128, 0.35);
      background: rgba(74, 222, 128, 0.08);
      color: #86efac;
    }
    .toast.err {
      border-color: rgba(248, 113, 113, 0.35);
      background: rgba(248, 113, 113, 0.08);
      color: #fca5a5;
    }
    .chip-scope {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      padding: 4px 10px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.1);
      border: 1px solid rgba(56, 189, 248, 0.35);
      color: #7dd3fc;
      cursor: pointer;
    }
    .copy-code {
      cursor: pointer;
      background: #18181b;
      border: 1px solid #27272a;
      color: #e4e4e7;
      padding: 2px 7px;
      border-radius: 6px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11px;
    }
    .copy-code:hover { border-color: #52525b; }
    .group-stack {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .group-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 12px 16px;
      background: #0d0d10;
      border-bottom: 1px solid #27272a;
    }
    .group-title {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      font-size: 14px;
      font-weight: 700;
    }
    .wrap { max-width: 1120px; padding: 20px 16px 40px; }
    .card { padding: 12px 14px; }
    .value { font-size: 22px; }
    .hidden { display: none !important; }

    .auth-card {
      max-width: 460px;
      margin: 48px auto;
      background: #111114;
      border: 1px solid #27272a;
      border-radius: 14px;
      padding: 24px;
    }
    .auth-tag {
      display: inline-block;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: #fbbf24;
      background: rgba(251, 191, 36, 0.1);
      border: 1px solid rgba(251, 191, 36, 0.3);
      border-radius: 999px;
      padding: 3px 10px;
      margin-bottom: 12px;
    }
    .auth-title {
      font-size: 18px;
      font-weight: 700;
      margin-bottom: 6px;
    }
    .auth-desc {
      font-size: 13px;
      color: #a1a1aa;
      line-height: 1.5;
      margin-bottom: 16px;
    }
    .auth-box {
      border-top: 1px solid #27272a;
      padding-top: 16px;
      margin-top: 14px;
    }
    .auth-label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: #a1a1aa;
      margin-bottom: 6px;
    }
    .input-row {
      display: flex;
      gap: 8px;
    }
    input[type="password"], input[type="search"] {
      width: 100%;
      background: #09090b;
      color: #f4f4f5;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 9px 12px;
      font-size: 13px;
      outline: none;
    }
    input[type="password"]:focus, input[type="search"]:focus {
      border-color: #71717a;
    }
    .auth-msg {
      font-size: 12px;
      color: #f87171;
      margin-top: 10px;
      min-height: 18px;
    }

    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
      margin-bottom: 20px;
    }
    .card {
      background: #111114;
      border: 1px solid #27272a;
      border-radius: 12px;
      padding: 16px;
    }
    .label {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: #a1a1aa;
      margin-bottom: 8px;
    }
    .value {
      font-size: 26px;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.15;
    }
    .meta {
      margin-top: 6px;
      font-size: 12px;
      color: #a1a1aa;
    }

    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
    }
    .search-wrap {
      flex: 1 1 260px;
      max-width: 380px;
    }
    .tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .tab {
      background: #141417;
      color: #a1a1aa;
      border: 1px solid #27272a;
      border-radius: 999px;
      padding: 5px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .tab.active {
      background: #f4f4f5;
      color: #09090b;
      border-color: #f4f4f5;
    }

    .section {
      background: #111114;
      border: 1px solid #27272a;
      border-radius: 12px;
      margin-bottom: 18px;
      overflow: hidden;
    }
    .section-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 14px 16px;
      border-bottom: 1px solid #27272a;
    }
    .section-title {
      font-size: 14px;
      font-weight: 700;
    }
    .section-sub {
      font-size: 12px;
      color: #a1a1aa;
    }
    .table-wrap {
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }
    th, td {
      padding: 10px 14px;
      text-align: left;
      border-bottom: 1px solid #1e1e22;
      vertical-align: top;
      white-space: nowrap;
    }
    th {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: #71717a;
      background: #0d0d10;
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255, 255, 255, 0.02); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; }
    .muted { color: #a1a1aa; font-size: 11.5px; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      border: 1px solid #27272a;
    }
    .b-ok { color: #4ade80; border-color: rgba(74, 222, 128, 0.3); background: rgba(74, 222, 128, 0.08); }
    .b-warn { color: #fbbf24; border-color: rgba(251, 191, 36, 0.3); background: rgba(251, 191, 36, 0.08); }
    .b-new { color: #38bdf8; border-color: rgba(56, 189, 248, 0.35); background: rgba(56, 189, 248, 0.1); }
    .b-muted { color: #a1a1aa; background: #18181b; }
    .b-err { color: #f87171; border-color: rgba(248, 113, 113, 0.3); background: rgba(248, 113, 113, 0.08); }
    .code-link {
      color: #e4e4e7;
      text-decoration: underline;
      text-decoration-color: #52525b;
    }
    .empty {
      padding: 24px 16px;
      text-align: center;
      color: #71717a;
      font-size: 13px;
    }
    .broadcast-box {
      padding: 18px 16px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .broadcast-grid {
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 12px;
      align-items: center;
    }
    .broadcast-textarea {
      width: 100%;
      min-height: 120px;
      resize: vertical;
      background: #0d0d10;
      border: 1px solid #27272a;
      border-radius: 10px;
      padding: 12px;
      color: #f4f4f5;
      font-family: inherit;
      font-size: 13.5px;
      line-height: 1.5;
    }
    .broadcast-textarea:focus, .broadcast-select:focus {
      outline: none;
      border-color: #52525b;
    }
    .broadcast-select {
      background: #0d0d10;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 8px 12px;
      color: #f4f4f5;
      font-size: 13px;
    }
    .broadcast-check {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      color: #d4d4d8;
      cursor: pointer;
    }
    .broadcast-status {
      font-size: 12.5px;
      color: #a1a1aa;
      padding: 10px 12px;
      border-radius: 8px;
      background: #0d0d10;
      border: 1px solid #27272a;
    }
  </style>
</head>
<body>
  <main class="wrap">
    <div class="header">
      <div>
        <h1 class="title">Dorm Inspector · Admin Console</h1>
        <p class="sub" id="admin-subtitle">Bot administrator access required</p>
      </div>
      <div class="actions">
        <span class="pill"><span class="dot"></span><span id="admin-status-pill">LOCKED</span></span>
        <button class="btn hidden" id="admin-refresh-btn" onclick="refreshAdminConsole()">Refresh</button>
        <a class="btn" href="/?portal=1">Dorm Portal</a>
        <a class="btn" href="/status">Public Status</a>
        <button class="btn hidden" id="admin-logout-btn" onclick="adminLogout()">Sign Out</button>
      </div>
    </div>

    <section id="admin-login-gate" class="auth-card">
      <span class="auth-tag">Admin Only</span>
      <h2 class="auth-title">Sign in to Admin Console</h2>
      <p class="auth-desc" id="admin-gate-desc">
        Authenticate as the configured bot administrator to manage dorms, member rosters, DM connections, AI keys, and fines.
      </p>

      <div id="admin-telegram-box" class="auth-box hidden">
        <span class="auth-label">Sign in with Telegram (ADMIN_ID)</span>
        <div id="admin-telegram-widget"></div>
      </div>

      <form id="admin-key-form" class="auth-box __ADMIN_KEY_FORM_CLASS__" onsubmit="submitAdminKey(event)">
        <label class="auth-label" id="admin-key-label" for="admin-key-input">__ADMIN_KEY_LABEL__</label>
        <div class="input-row">
          <input id="admin-key-input" type="password" autocomplete="off" placeholder="__ADMIN_KEY_PLACEHOLDER__" required>
          <button type="submit" class="btn btn-primary">Unlock</button>
        </div>
      </form>

      <p id="admin-auth-msg" class="auth-msg"></p>
    </section>

    <div id="admin-content" class="hidden">
      <div id="admin-action-toast" class="toast hidden"></div>

      <div class="grid">
        <section class="card">
          <div class="label">Dorms</div>
          <div class="value" id="kpi-dorms">0</div>
          <div class="meta" id="kpi-dorms-meta">--</div>
        </section>
        <section class="card">
          <div class="label">Users</div>
          <div class="value" id="kpi-users">0</div>
          <div class="meta" id="kpi-users-meta">--</div>
        </section>
        <section class="card">
          <div class="label">Weeks &amp; AI</div>
          <div class="value" id="kpi-ai">0</div>
          <div class="meta" id="kpi-ai-meta">--</div>
        </section>
        <section class="card">
          <div class="label">Unpaid Fines</div>
          <div class="value" id="kpi-fines">0 ETB</div>
          <div class="meta" id="kpi-fines-meta">--</div>
        </section>
      </div>

      <div class="toolbar">
        <div class="view-tabs" id="admin-view-tabs">
          <button class="view-tab active" data-view="dorms" onclick="switchAdminView('dorms')">Dorms (<span id="dorms-tab-count">0</span>)</button>
          <button class="view-tab" data-view="members" onclick="switchAdminView('members')">Members (<span id="members-tab-count">0</span>)</button>
          <button class="view-tab" data-view="dm" onclick="switchAdminView('dm')">DM-Only (<span id="dm-tab-count">0</span>)</button>
          <button class="view-tab" data-view="broadcast" onclick="switchAdminView('broadcast')">Broadcast</button>
        </div>
        <div class="search-wrap">
          <input id="admin-search" type="search" placeholder="Search dorms, codes, users, @username, or ID..." oninput="renderMinimalWorkspace()">
        </div>
      </div>

      <div class="subbar">
        <div class="tabs" id="dorm-filter-tabs">
          <button class="tab active" data-filter="all" onclick="setDormFilter('all', this)">All</button>
          <button class="tab" data-filter="active" onclick="setDormFilter('active', this)">Active</button>
          <button class="tab" data-filter="setup" onclick="setDormFilter('setup', this)">In Setup</button>
          <button class="tab" data-filter="new" onclick="setDormFilter('new', this)">New (7d)</button>
          <button class="tab" data-filter="ai" onclick="setDormFilter('ai', this)">Custom AI</button>
        </div>
        <div class="tabs hidden" id="member-filter-tabs">
          <button class="tab active" data-ufilter="all" onclick="setUserFilter('all', this)">All</button>
          <button class="tab" data-ufilter="dm" onclick="setUserFilter('dm', this)">DM Connected</button>
          <button class="tab" data-ufilter="admins" onclick="setUserFilter('admins', this)">Dorm Admins</button>
          <button class="tab" data-ufilter="nodm" onclick="setUserFilter('nodm', this)">No DM</button>
        </div>
        <button id="scoped-dorm-chip" class="chip-scope hidden" onclick="clearDormScope()"></button>
      </div>

      <section id="panel-dorms" class="section">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Dorm</th>
                <th>Admin</th>
                <th>Roster</th>
                <th>Progress &amp; Fines</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="admin-dorms-body"></tbody>
          </table>
        </div>
      </section>

      <div id="panel-members" class="group-stack hidden"></div>

      <section id="panel-dm" class="section hidden">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>User</th>
                <th>DM Status</th>
                <th>Last Seen</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="admin-standalone-body"></tbody>
          </table>
        </div>
      </section>

      <section id="panel-broadcast" class="section hidden">
        <div class="section-head">
          <div>
            <div class="section-title">One-Click Announcement Broadcast</div>
            <div class="section-sub">Send updates or channel invites to connected DM users and active dorm groups (rate-limited safely).</div>
          </div>
          <button type="button" class="btn btn-xs" onclick="fillBroadcastTemplate()">Insert Channel Invite</button>
        </div>
        <div class="broadcast-box">
          <div class="broadcast-grid">
            <label class="broadcast-check">
              <input id="broadcast-include-channel" type="checkbox" checked>
              Attach "📢 Join Announcement Channel" button (t.me/tinat_et)
            </label>
            <select id="broadcast-audience" class="broadcast-select">
              <option value="both">DM Users &amp; Active Dorm Groups</option>
              <option value="dms">Connected DM Users Only</option>
              <option value="groups">Active Dorm Groups Only</option>
            </select>
          </div>
          <textarea id="broadcast-message" class="broadcast-textarea" maxlength="3800" placeholder="Write a platform-wide announcement (e.g. new features, maintenance notice, or invitation to https://t.me/tinat_et)..."></textarea>
          <div class="row-actions" style="justify-content: space-between; align-items: center;">
            <div class="muted">Always test on your own DM before sending to everyone.</div>
            <div class="row-actions">
              <button type="button" class="btn" onclick="submitAdminBroadcast(true)">Send Test to Me</button>
              <button type="button" id="broadcast-send-btn" class="btn" style="background:#f4f4f5;color:#09090b;border-color:#f4f4f5;" onclick="submitAdminBroadcast(false)">Send Broadcast</button>
            </div>
          </div>
          <div id="broadcast-status-box" class="broadcast-status">Status: Idle</div>
        </div>
      </section>

      <span id="dorms-visible-count" class="hidden">0</span>
      <span id="users-visible-count" class="hidden">0</span>
      <span id="standalone-count" class="hidden">0</span>
      <div id="standalone-users-section" class="hidden"></div>
    </div>
  </main>

  <script>
    let adminData = null;
    let activeDormFilter = 'all';
    let activeUserFilter = 'all';
    let telegramWidgetMounted = false;

    function escapeHtml(value) {
      return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function formatShortTime(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16);
      return d.toLocaleString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
    }

    async function mountAdminTelegramWidget() {
      if (telegramWidgetMounted) return;
      const box = document.getElementById('admin-telegram-box');
      const container = document.getElementById('admin-telegram-widget');
      try {
        const res = await fetch('/api/auth/config', { cache: 'no-store' });
        const cfg = await res.json();
        const username = (cfg.bot_username || '').replace(/^@/, '');
        if (!username || !container) return;
        const script = document.createElement('script');
        script.async = true;
        script.src = 'https://telegram.org/js/telegram-widget.js?22';
        script.setAttribute('data-telegram-login', username);
        script.setAttribute('data-size', 'medium');
        script.setAttribute('data-userpic', 'false');
        script.setAttribute('data-onauth', 'onAdminTelegramAuth(user)');
        container.appendChild(script);
        box.classList.remove('hidden');
        telegramWidgetMounted = true;
      } catch (err) {
        // Fallback auth message handled by checkAdminSession
      }
    }

    async function onAdminTelegramAuth(user) {
      const msg = document.getElementById('admin-auth-msg');
      if (msg) msg.innerText = 'Verifying Telegram sign-in...';
      try {
        const res = await fetch('/api/auth/telegram', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(user)
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Telegram sign-in failed.');
        await initAdminPage();
      } catch (err) {
        if (msg) msg.innerText = err.message || 'Telegram sign-in failed.';
      }
    }

    async function submitAdminKey(event) {
      event.preventDefault();
      const input = document.getElementById('admin-key-input');
      const msg = document.getElementById('admin-auth-msg');
      if (!input) return;
      if (msg) msg.innerText = '';
      try {
        const res = await fetch('/api/admin/login', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ access_key: input.value })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Invalid admin key.');
        input.value = '';
        await initAdminPage();
      } catch (err) {
        if (msg) msg.innerText = err.message || 'Sign-in failed.';
      }
    }

    async function adminLogout() {
      try {
        await fetch('/api/admin/logout', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: '{}'
        });
      } finally {
        adminData = null;
        await initAdminPage();
      }
    }

    function setDormFilter(filter, btn) {
      activeDormFilter = filter;
      document.querySelectorAll('#dorm-filter-tabs .tab').forEach(t => t.classList.remove('active'));
      if (btn) btn.classList.add('active');
      if (typeof renderMinimalWorkspace === 'function') {
        renderMinimalWorkspace();
      } else {
        renderAdminTables();
      }
    }

    function setUserFilter(filter, btn) {
      activeUserFilter = filter;
      btn.parentElement.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
      if (btn) btn.classList.add('active');
      if (typeof renderMinimalWorkspace === 'function') {
        renderMinimalWorkspace();
      } else {
        renderAdminTables();
      }
    }

    function renderAdminTables() {
      if (!adminData) return;
      const query = (document.getElementById('admin-search').value || '').trim().toLowerCase();

      const dorms = (adminData.dorms || []).filter(d => {
        if (activeDormFilter === 'new' && !d.is_new) return false;
        if (activeDormFilter === 'active' && d.status !== 'active') return false;
        if (activeDormFilter === 'setup' && d.status === 'active') return false;
        if (activeDormFilter === 'ai' && !d.has_ai_key) return false;
        if (!query) return true;
        const hay = `${d.dorm_name} ${d.dorm_code} ${d.dorm_id} ${d.admin_name} ${d.admin_username} ${d.admin_id}`.toLowerCase();
        return hay.includes(query);
      });

      document.getElementById('dorms-visible-count').innerText = dorms.length;
      const dormsBody = document.getElementById('admin-dorms-body');
      if (dorms.length === 0) {
        dormsBody.innerHTML = '<tr><td colspan="7" class="empty">No matching dorms found.</td></tr>';
      } else {
        dormsBody.innerHTML = dorms.map(d => {
          const statusBadge = d.status === 'active'
            ? '<span class="badge b-ok">active</span>'
            : '<span class="badge b-warn">setup</span>';
          const newBadge = d.is_new ? ' <span class="badge b-new">NEW</span>' : '';
          const topicLine = d.topic_id ? ` · Topic ${escapeHtml(d.topic_id)}` : '';
          const expected = d.expected_members ? ` / ${escapeHtml(d.expected_members)}` : '';
          const aiBadge = d.has_ai_key
            ? '<span class="badge b-ok">Dorm AI Set</span>'
            : '<span class="badge b-muted">No Dorm AI</span>';
          const admUser = d.admin_username ? `@${escapeHtml(d.admin_username)} · ` : '';
          const finesBadge = d.unpaid_fines_etb > 0
            ? `<span class="badge b-err">${escapeHtml(d.unpaid_fines_etb)} ETB unpaid</span>`
            : '<span class="badge b-muted">0 unpaid</span>';
          const codeHtml = d.dorm_code
            ? `<a class="code-link mono" href="/?code=${encodeURIComponent(d.dorm_code)}">${escapeHtml(d.dorm_code)}</a>`
            : '<span class="muted">—</span>';
          return `
            <tr>
              <td>
                <div><strong>${escapeHtml(d.dorm_name)}</strong>${newBadge}</div>
                <div style="margin-top:4px;">${statusBadge} <span class="muted">Starts ${escapeHtml(d.start_date || '—')}</span></div>
              </td>
              <td>
                <div>${codeHtml}</div>
                <div class="muted mono">${escapeHtml(d.dorm_id)}${topicLine}</div>
              </td>
              <td>
                <div>${escapeHtml(d.admin_name)}</div>
                <div class="muted mono">${admUser}${escapeHtml(d.admin_id)}</div>
              </td>
              <td>
                <div><strong>${escapeHtml(d.member_count)}${expected}</strong></div>
                <div class="muted">${escapeHtml(d.connected_members)} DM connected</div>
              </td>
              <td>
                <div>${aiBadge}</div>
                <div class="muted">${escapeHtml(d.completed_weeks)}/${escapeHtml(d.total_weeks)} wks · ${escapeHtml(d.latest_week_status)}</div>
              </td>
              <td>
                <div>${finesBadge}</div>
                <div class="muted">Fine: ${escapeHtml(d.fine_amount)} ETB</div>
              </td>
              <td>
                <div>${escapeHtml(formatShortTime(d.created_at))}</div>
                <div class="muted">Upd: ${escapeHtml(formatShortTime(d.updated_at))}</div>
              </td>
            </tr>
          `;
        }).join('');
      }

      const memberships = (adminData.memberships || []).filter(m => {
        if (activeUserFilter === 'dm' && !m.dm_connected) return false;
        if (activeUserFilter === 'admins' && !m.is_admin) return false;
        if (activeUserFilter === 'nodm' && m.dm_connected) return false;
        if (!query) return true;
        const hay = `${m.name} ${m.username} ${m.user_id} ${m.dorm_name} ${m.dorm_code}`.toLowerCase();
        return hay.includes(query);
      });

      document.getElementById('users-visible-count').innerText = memberships.length;
      const usersBody = document.getElementById('admin-users-body');
      if (memberships.length === 0) {
        usersBody.innerHTML = '<tr><td colspan="6" class="empty">No matching members found.</td></tr>';
      } else {
        usersBody.innerHTML = memberships.map(m => {
          const uname = m.username ? `@${escapeHtml(m.username)} · ` : '';
          const roleBadge = m.is_admin
            ? '<span class="badge b-warn">Admin</span>'
            : '<span class="badge b-muted">Member</span>';
          const dmBadge = m.dm_connected
            ? '<span class="badge b-ok">Connected</span>'
            : '<span class="badge b-muted">Not started</span>';
          const newBadge = m.is_new ? ' <span class="badge b-new">NEW</span>' : '';
          return `
            <tr>
              <td>
                <div><strong>${escapeHtml(m.name)}</strong>${newBadge}</div>
                <div class="muted mono">${uname}${escapeHtml(m.user_id)}</div>
              </td>
              <td>
                <div>${escapeHtml(m.dorm_name)}</div>
                <div class="muted mono">${escapeHtml(m.dorm_code || m.dorm_id)}</div>
              </td>
              <td>${roleBadge}</td>
              <td>${dmBadge}</td>
              <td class="mono">${escapeHtml(m.tsidat_balance)}</td>
              <td>${escapeHtml(formatShortTime(m.joined_at))}</td>
            </tr>
          `;
        }).join('');
      }

      const standalone = (adminData.standalone_users || []).filter(u => {
        if (!query) return true;
        return `${u.name} ${u.username} ${u.user_id}`.toLowerCase().includes(query);
      });
      const standaloneSection = document.getElementById('standalone-users-section');
      document.getElementById('standalone-count').innerText = standalone.length;
      if (standalone.length > 0) {
        standaloneSection.classList.remove('hidden');
        document.getElementById('admin-standalone-body').innerHTML = standalone.map(u => {
          const uname = u.username ? `@${escapeHtml(u.username)} · ` : '';
          const dmBadge = u.dm_connected
            ? '<span class="badge b-ok">Connected</span>'
            : '<span class="badge b-muted">Not started</span>';
          return `
            <tr>
              <td>
                <div><strong>${escapeHtml(u.name)}</strong></div>
                <div class="muted mono">${uname}${escapeHtml(u.user_id)}</div>
              </td>
              <td>${dmBadge}</td>
              <td>${escapeHtml(formatShortTime(u.updated_at))}</td>
            </tr>
          `;
        }).join('');
      } else {
        standaloneSection.classList.add('hidden');
      }
    }

    async function loadAdminOverview() {
      const res = await fetch('/api/admin/overview', {
        credentials: 'same-origin',
        cache: 'no-store'
      });
      if (!res.ok) {
        await initAdminPage();
        return;
      }
      adminData = await res.json();
      const s = adminData.summary || {};
      const ai = adminData.ai || {};
      const db = adminData.database || {};

      document.getElementById('admin-subtitle').innerText =
        `${adminData.current_date || ''} · ${db.engine || 'DB'} · Platform Admin View`;
      document.getElementById('admin-status-pill').innerText = (adminData.status || 'ONLINE').toUpperCase();

      document.getElementById('kpi-dorms').innerText = s.total_dorms ?? 0;
      document.getElementById('kpi-dorms-meta').innerText =
        `${s.active_dorms ?? 0} active · ${s.setup_dorms ?? 0} setup · ${s.new_dorms_7d ?? 0} new (7d)`;

      document.getElementById('kpi-users').innerText = s.unique_users ?? 0;
      document.getElementById('kpi-users-meta').innerText =
        `${s.connected_users ?? 0} DM connected · ${s.dm_only_users ?? 0} DM-only`;

      document.getElementById('kpi-ai').innerText = `${s.dorms_with_ai ?? 0} Dorm Keys`;
      document.getElementById('kpi-ai-meta').innerText =
        `${ai.server_ai_set ? 'Server AI set' : 'Server AI off'} · ${s.completed_weeks ?? 0} done · ${s.pending_reviews ?? 0} pending`;

      document.getElementById('kpi-fines').innerText = `${s.total_unpaid_fines_etb ?? 0} ETB`;
      document.getElementById('kpi-fines-meta').innerText =
        `Paid: ${s.total_paid_fines_etb ?? 0} ETB · Uptime: ${adminData.uptime || '--'}`;

      renderAdminTables();
    }

    let activeAdminView = 'dorms';
    let scopedDormId = null;
    let scopedDormLabel = '';

    function showAdminToast(message, isError = false) {
      const el = document.getElementById('admin-action-toast');
      if (!el) return;
      el.innerText = message;
      el.className = `toast ${isError ? 'err' : 'ok'}`;
    }

    async function copyDormCodeText(code, btn) {
      if (!code) return;
      try {
        await navigator.clipboard.writeText(code);
        if (btn) {
          const prev = btn.innerText;
          btn.innerText = 'Copied';
          setTimeout(() => { btn.innerText = prev; }, 1200);
        }
      } catch (e) {
        showAdminToast(`Dorm code: ${code}`);
      }
    }

    function switchAdminView(view) {
      activeAdminView = view;
      document.querySelectorAll('#admin-view-tabs .view-tab').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.view === view);
      });
      document.getElementById('panel-dorms').classList.toggle('hidden', view !== 'dorms');
      document.getElementById('panel-members').classList.toggle('hidden', view !== 'members');
      document.getElementById('panel-dm').classList.toggle('hidden', view !== 'dm');
      document.getElementById('panel-broadcast').classList.toggle('hidden', view !== 'broadcast');

      document.getElementById('dorm-filter-tabs').classList.toggle('hidden', view !== 'dorms');
      document.getElementById('member-filter-tabs').classList.toggle('hidden', view !== 'members');
      if (view === 'broadcast') {
        pollBroadcastStatus();
      }

      const chip = document.getElementById('scoped-dorm-chip');
      if (chip) {
        chip.classList.toggle('hidden', !(view === 'members' && scopedDormId !== null));
      }
      renderMinimalWorkspace();
    }

    function inspectDormMembers(dormId) {
      const dorm = (adminData && adminData.dorms || []).find(d => d.dorm_id === dormId);
      scopedDormId = dormId;
      scopedDormLabel = dorm ? dorm.dorm_name : `Dorm ${dormId}`;
      const chip = document.getElementById('scoped-dorm-chip');
      if (chip) {
        chip.innerText = `Dorm: ${scopedDormLabel} ×`;
      }
      switchAdminView('members');
    }

    function clearDormScope() {
      scopedDormId = null;
      scopedDormLabel = '';
      const chip = document.getElementById('scoped-dorm-chip');
      if (chip) chip.classList.add('hidden');
      renderMinimalWorkspace();
    }

    function renderMinimalWorkspace() {
      if (!adminData) return;
      const query = (document.getElementById('admin-search').value || '').trim().toLowerCase();

      const dorms = (adminData.dorms || []).filter(d => {
        if (activeDormFilter === 'new' && !d.is_new) return false;
        if (activeDormFilter === 'active' && d.status !== 'active') return false;
        if (activeDormFilter === 'setup' && d.status === 'active') return false;
        if (activeDormFilter === 'ai' && !d.has_ai_key) return false;
        if (!query) return true;
        const hay = `${d.dorm_name} ${d.dorm_code} ${d.dorm_id} ${d.admin_name} ${d.admin_username} ${d.admin_id}`.toLowerCase();
        return hay.includes(query);
      });

      const members = (adminData.memberships || []).filter(m => {
        if (scopedDormId !== null && m.dorm_id !== scopedDormId) return false;
        if (activeUserFilter === 'dm' && !m.dm_connected) return false;
        if (activeUserFilter === 'admins' && !m.is_admin) return false;
        if (activeUserFilter === 'nodm' && m.dm_connected) return false;
        if (!query) return true;
        const hay = `${m.name} ${m.username} ${m.user_id} ${m.dorm_name} ${m.dorm_code}`.toLowerCase();
        return hay.includes(query);
      });

      const standalone = (adminData.standalone_users || []).filter(u => {
        if (!query) return true;
        const hay = `${u.name} ${u.username} ${u.user_id}`.toLowerCase();
        return hay.includes(query);
      });

      document.getElementById('dorms-tab-count').innerText = dorms.length;
      document.getElementById('members-tab-count').innerText = members.length;
      document.getElementById('dm-tab-count').innerText = standalone.length;

      const dormsBody = document.getElementById('admin-dorms-body');
      if (dorms.length === 0) {
        dormsBody.innerHTML = '<tr><td colspan="5" class="empty">No matching dorms.</td></tr>';
      } else {
        dormsBody.innerHTML = dorms.map(d => {
          const statusBadge = d.status === 'active'
            ? '<span class="badge b-ok">Active</span>'
            : '<span class="badge b-warn">Setup</span>';
          const newBadge = d.is_new ? ' <span class="badge b-new">New</span>' : '';
          const aiBadge = d.has_ai_key ? ' <span class="badge b-ok">AI</span>' : '';
          const weekLabel = d.latest_week_status && d.latest_week_status !== 'none'
            ? `<span class="badge b-muted">${escapeHtml(d.latest_week_status)}</span>`
            : '<span class="muted">No weeks</span>';
          const fineHtml = d.unpaid_fines_etb > 0
            ? `<span class="badge b-err">${d.unpaid_fines_etb} ETB unpaid</span>`
            : `<span class="muted">0 ETB unpaid</span>`;
          const portalUrl = `/?code=${encodeURIComponent(d.dorm_code || '')}`;
          const safeCode = escapeHtml(d.dorm_code || '');
          const cleanUsername = d.admin_username ? `@${escapeHtml(d.admin_username)}` : `ID ${escapeHtml(d.admin_id)}`;
          return `<tr>
            <td>
              <div><strong>${escapeHtml(d.dorm_name)}</strong> ${statusBadge}${newBadge}${aiBadge}</div>
              <div style="margin-top:4px;display:flex;align-items:center;gap:6px;">
                <button class="copy-code" onclick="copyDormCodeText('${safeCode}', this)" title="Copy dorm code">${safeCode}</button>
                <span class="mono muted">${escapeHtml(d.dorm_id)}</span>
              </div>
            </td>
            <td>
              <div>${escapeHtml(d.admin_name)}</div>
              <div class="muted">${cleanUsername}</div>
            </td>
            <td>
              <div>${d.member_count}${d.expected_members ? '/' + d.expected_members : ''} members</div>
              <div class="muted">${d.connected_members} DM · ${d.cleaners_per_week}/wk</div>
            </td>
            <td>
              <div>${d.completed_weeks}/${d.total_weeks} wks ${weekLabel}</div>
              <div style="margin-top:4px;">${fineHtml}</div>
            </td>
            <td>
              <div class="row-actions">
                <a class="btn btn-xs" href="${portalUrl}" target="_blank" rel="noopener">Open</a>
                <button class="btn btn-xs" onclick="inspectDormMembers(${d.dorm_id})">Members</button>
                <button class="btn btn-xs" onclick="runDormAction(${d.dorm_id}, 'announce')">Announce Week</button>
                <button class="btn btn-xs" onclick="runDormAction(${d.dorm_id}, 'rotate')">New Code</button>
                ${d.unpaid_fines_etb > 0 ? `<button class="btn btn-xs" onclick="runDormAction(${d.dorm_id}, 'clear_fines')">Clear Fines</button>` : ''}
                ${d.has_ai_key ? `<button class="btn btn-xs" onclick="runDormAction(${d.dorm_id}, 'clear_ai')">Remove AI</button>` : ''}
                <button class="btn btn-xs btn-danger" onclick="runDormAction(${d.dorm_id}, 'delete')">Delete</button>
              </div>
            </td>
          </tr>`;
        }).join('');
      }

      const membersContainer = document.getElementById('panel-members');
      if (members.length === 0) {
        const emptyTitle = scopedDormLabel ? `No matching members in ${escapeHtml(scopedDormLabel)}.` : 'No matching members.';
        membersContainer.innerHTML = `<section class="section"><div class="empty">${emptyTitle}</div></section>`;
      } else {
        const dormOrder = [];
        const dormMap = new Map();
        (adminData.dorms || []).forEach(d => {
          dormMap.set(d.dorm_id, d);
          dormOrder.push(d.dorm_id);
        });

        const grouped = new Map();
        members.forEach(m => {
          if (!grouped.has(m.dorm_id)) grouped.set(m.dorm_id, []);
          grouped.get(m.dorm_id).push(m);
        });

        const orderedGroupIds = dormOrder.filter(id => grouped.has(id));
        grouped.forEach((_, id) => {
          if (!orderedGroupIds.includes(id)) orderedGroupIds.push(id);
        });

        membersContainer.innerHTML = orderedGroupIds.map(dId => {
          const dorm = dormMap.get(dId);
          const groupMembers = grouped.get(dId) || [];
          groupMembers.sort((a, b) => (b.is_admin ? 1 : 0) - (a.is_admin ? 1 : 0));

          const dName = dorm ? dorm.dorm_name : (groupMembers[0].dorm_name || `Dorm ${dId}`);
          const dCode = dorm ? (dorm.dorm_code || '') : (groupMembers[0].dorm_code || '');
          const dStatus = dorm ? dorm.status : (groupMembers[0].dorm_status || 'active');
          const statusBadge = dStatus === 'active'
            ? '<span class="badge b-ok">Active</span>'
            : '<span class="badge b-warn">Setup</span>';
          const safeCode = escapeHtml(dCode);
          const portalUrl = `/?code=${encodeURIComponent(dCode)}`;
          const dmConnectedCount = groupMembers.filter(x => x.dm_connected).length;

          const rowsHtml = groupMembers.map(m => {
            const roleBadge = m.is_admin ? '<span class="badge b-warn">Admin</span>' : '<span class="badge b-muted">Member</span>';
            const pairText = m.pair_number ? ` · P${m.pair_number}` : '';
            const dmBadge = m.dm_connected ? '<span class="badge b-ok">DM OK</span>' : '<span class="badge b-err">No DM</span>';
            const newBadge = m.is_new ? ' <span class="badge b-new">New</span>' : '';
            return `<tr>
              <td>
                <div><strong>${escapeHtml(m.name)}</strong>${newBadge}</div>
                <div class="muted">${m.username ? '@' + escapeHtml(m.username) + ' · ' : ''}${escapeHtml(m.user_id)}</div>
              </td>
              <td>${roleBadge}<span class="muted">${pairText}</span></td>
              <td>${dmBadge} <span class="muted">· ${m.tsidat_balance} Tsidat</span></td>
              <td class="muted">${formatShortTime(m.joined_at)}</td>
              <td>
                <div class="row-actions">
                  <button class="btn btn-xs btn-danger" onclick="runMemberAction(${m.dorm_id}, ${m.user_id})">Delete</button>
                </div>
              </td>
            </tr>`;
          }).join('');

          return `<section class="section" style="margin-bottom:0;">
            <div class="group-head">
              <div class="group-title">
                <span>${escapeHtml(dName)}</span>
                ${statusBadge}
                ${dCode ? `<button class="copy-code" onclick="copyDormCodeText('${safeCode}', this)" title="Copy dorm code">${safeCode}</button>` : ''}
                <span class="muted">${groupMembers.length} member${groupMembers.length === 1 ? '' : 's'} · ${dmConnectedCount} DM</span>
              </div>
              <div class="row-actions">
                ${dCode ? `<a class="btn btn-xs" href="${portalUrl}" target="_blank" rel="noopener">Open</a>` : ''}
                <button class="btn btn-xs btn-danger" onclick="runDormAction(${dId}, 'delete')">Delete Dorm</button>
              </div>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>User</th>
                    <th>Role</th>
                    <th>DM &amp; Tsidat</th>
                    <th>Joined</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>
          </section>`;
        }).join('');
      }

      const standaloneBody = document.getElementById('admin-standalone-body');
      if (standalone.length === 0) {
        standaloneBody.innerHTML = '<tr><td colspan="4" class="empty">No DM-only users.</td></tr>';
      } else {
        standaloneBody.innerHTML = standalone.map(u => {
          const dmBadge = u.dm_connected ? '<span class="badge b-ok">DM OK</span>' : '<span class="badge b-muted">Seen</span>';
          return `<tr>
            <td>
              <div><strong>${escapeHtml(u.name)}</strong></div>
              <div class="muted">${u.username ? '@' + escapeHtml(u.username) + ' · ' : ''}${escapeHtml(u.user_id)}</div>
            </td>
            <td>${dmBadge}</td>
            <td class="muted">${formatShortTime(u.updated_at)}</td>
            <td>
              <div class="row-actions">
                <button class="btn btn-xs btn-danger" onclick="runStandaloneUserDelete(${u.user_id})">Delete</button>
              </div>
            </td>
          </tr>`;
        }).join('');
      }
    }

    async function runMemberAction(dormId, userId) {
      const member = (adminData && adminData.memberships || []).find(m => m.dorm_id === dormId && m.user_id === userId);
      const userLabel = member ? member.name : `User ${userId}`;
      const dormLabel = member ? member.dorm_name : `Dorm ${dormId}`;
      if (!confirm(`Remove ${userLabel} from ${dormLabel}?`)) return;

      try {
        const res = await fetch(`/api/admin/dorms/${dormId}/members/${userId}`, {
          method: 'DELETE',
          credentials: 'same-origin',
        });
        const payload = await res.json();
        if (!res.ok) throw new Error(payload.detail || 'Could not remove member.');
        showAdminToast(`Removed ${payload.name || userLabel} from ${payload.dorm_name || dormLabel}.`);
        await refreshAdminConsole();
      } catch (err) {
        showAdminToast(err.message || 'Member removal failed.', true);
      }
    }

    async function runStandaloneUserDelete(userId) {
      const user = (adminData && adminData.standalone_users || []).find(u => u.user_id === userId);
      const userLabel = user ? user.name : `User ${userId}`;
      if (!confirm(`Delete DM-only user ${userLabel}?`)) return;

      try {
        const res = await fetch(`/api/admin/users/${userId}`, {
          method: 'DELETE',
          credentials: 'same-origin',
        });
        const payload = await res.json();
        if (!res.ok) throw new Error(payload.detail || 'Could not delete user.');
        showAdminToast(`Deleted user ${payload.name || userLabel}.`);
        await refreshAdminConsole();
      } catch (err) {
        showAdminToast(err.message || 'User deletion failed.', true);
      }
    }

    async function runDormAction(dormId, action) {
      const dorm = (adminData && adminData.dorms || []).find(d => d.dorm_id === dormId);
      const label = dorm ? `${dorm.dorm_name} (${dorm.dorm_code})` : `Dorm ${dormId}`;

      if (action === 'announce' && !confirm(`Trigger this week's Telegram announcement immediately for ${label}?`)) return;
      if (action === 'rotate' && !confirm(`Generate a new dorm code for ${label}? Existing code links will stop working.`)) return;
      if (action === 'clear_fines' && !confirm(`Mark all unpaid fines as paid for ${label}?`)) return;
      if (action === 'clear_ai' && !confirm(`Remove custom AI key for ${label}?`)) return;
      if (action === 'delete' && !confirm(`PERMANENTLY DELETE ${label} (${dorm ? dorm.member_count : 0} members)? This cannot be undone.`)) return;

      const endpoints = {
        announce: { url: `/api/admin/dorms/${dormId}/announce-week`, method: 'POST' },
        rotate: { url: `/api/admin/dorms/${dormId}/rotate-code`, method: 'POST' },
        clear_fines: { url: `/api/admin/dorms/${dormId}/clear-fines`, method: 'POST' },
        clear_ai: { url: `/api/admin/dorms/${dormId}/clear-ai`, method: 'POST' },
        delete: { url: `/api/admin/dorms/${dormId}`, method: 'DELETE' },
      };
      const cfg = endpoints[action];
      if (!cfg) return;

      try {
        const res = await fetch(cfg.url, {
          method: cfg.method,
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: cfg.method === 'POST' ? '{}' : undefined,
        });
        const payload = await res.json();
        if (!res.ok) throw new Error(payload.detail || 'Action failed.');

        if (action === 'announce') showAdminToast(payload.detail || `Week announced for ${label}.`);
        else if (action === 'rotate') showAdminToast(`New dorm code for ${dorm ? dorm.dorm_name : dormId}: ${payload.dorm_code}`);
        else if (action === 'clear_fines') showAdminToast(`Cleared ${payload.cleared_count} unpaid fine record(s) for ${label}.`);
        else if (action === 'clear_ai') showAdminToast(`Removed custom AI key for ${label}.`);
        else if (action === 'delete') {
          if (scopedDormId === dormId) clearDormScope();
          showAdminToast(`Deleted ${payload.dorm_name}.`);
        }
        await refreshAdminConsole();
      } catch (err) {
        showAdminToast(err.message || 'Admin action failed.', true);
      }
    }

    let broadcastPollTimer = null;

    function fillBroadcastTemplate() {
      const box = document.getElementById('broadcast-message');
      if (!box) return;
      box.value = [
        'Hello everyone! Follow our official Dorm Inspector Announcement Channel for bot updates, new features, and tips:',
        '',
        'https://t.me/tinat_et',
        '',
        'Tap the button below to join!'
      ].join('\\n');
    }

    function renderBroadcastStatus(state) {
      const el = document.getElementById('broadcast-status-box');
      const btn = document.getElementById('broadcast-send-btn');
      if (!el) return;
      const status = (state && state.status) || 'idle';
      if (btn) btn.disabled = Boolean(state && state.running);
      if (status === 'idle') {
        el.innerText = 'Status: Idle';
        return;
      }
      const total = state.total ?? 0;
      const sent = state.sent ?? 0;
      const blocked = state.blocked ?? 0;
      const failed = state.failed ?? 0;
      const errNote = state.error ? ` · Error: ${state.error}` : '';
      el.innerText = `Status: ${status.toUpperCase()} (${state.audience || 'both'}) — Sent ${sent}/${total} · Blocked/Skipped ${blocked} · Failed ${failed}${errNote}`;
    }

    async function pollBroadcastStatus() {
      try {
        const res = await fetch('/api/admin/broadcast/status', {
          credentials: 'same-origin',
          cache: 'no-store'
        });
        if (!res.ok) return;
        const data = await res.json();
        renderBroadcastStatus(data);
        if (data.running) {
          if (!broadcastPollTimer) {
            broadcastPollTimer = setTimeout(() => {
              broadcastPollTimer = null;
              pollBroadcastStatus();
            }, 1200);
          }
        } else if (broadcastPollTimer) {
          clearTimeout(broadcastPollTimer);
          broadcastPollTimer = null;
        }
      } catch (e) {
        // Ignore transient poll errors
      }
    }

    async function submitAdminBroadcast(testOnly) {
      const msgEl = document.getElementById('broadcast-message');
      const audEl = document.getElementById('broadcast-audience');
      const chanEl = document.getElementById('broadcast-include-channel');
      const message = (msgEl ? msgEl.value : '').trim();
      const audience = audEl ? audEl.value : 'both';
      const includeChannel = chanEl ? Boolean(chanEl.checked) : true;

      if (!message) {
        showAdminToast('Write a broadcast message first.', true);
        return;
      }
      if (!testOnly) {
        const audLabel = audience === 'dms' ? 'all connected DM users' : (audience === 'groups' ? 'all active dorm groups' : 'all connected DM users and active dorm groups');
        if (!confirm(`Send this broadcast to ${audLabel}?`)) return;
      }

      try {
        const res = await fetch('/api/admin/broadcast', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            message,
            audience,
            include_channel_button: includeChannel,
            test_only: Boolean(testOnly)
          })
        });
        const payload = await res.json();
        if (!res.ok) throw new Error(payload.detail || 'Broadcast request failed.');
        if (testOnly) {
          showAdminToast(`Test DM sent to admin (${payload.target_id}).`);
        } else {
          showAdminToast(`Broadcast started to ${payload.total} target(s).`);
          renderBroadcastStatus(payload);
          pollBroadcastStatus();
        }
      } catch (err) {
        showAdminToast(err.message || 'Broadcast failed.', true);
      }
    }

    async function refreshAdminConsole() {
      const res = await fetch('/api/admin/overview', {
        credentials: 'same-origin',
        cache: 'no-store'
      });
      if (res.status === 401 || res.status === 403) {
        await initAdminPage();
        return;
      }
      if (!res.ok) {
        throw new Error('Failed to load admin overview.');
      }
      adminData = await res.json();
      const s = adminData.summary || {};
      const ai = adminData.ai || {};
      const dbInfo = adminData.database || {};

      document.getElementById('admin-status-pill').innerText = 'ADMIN LIVE';
      document.getElementById('admin-subtitle').innerText =
        `${dbInfo.engine || 'DB'} · ${s.total_dorms ?? 0} dorms · ${s.unique_users ?? 0} users · ${adminData.uptime || '--'}`;

      document.getElementById('kpi-dorms').innerText = s.total_dorms ?? 0;
      document.getElementById('kpi-dorms-meta').innerText =
        `${s.active_dorms ?? 0} active · ${s.setup_dorms ?? 0} setup · ${s.new_dorms_7d ?? 0} new`;

      document.getElementById('kpi-users').innerText = s.unique_users ?? 0;
      document.getElementById('kpi-users-meta').innerText =
        `${s.connected_users ?? 0} DM connected · ${s.dm_only_users ?? 0} DM-only`;

      document.getElementById('kpi-ai').innerText = `${s.completed_weeks ?? 0} Done`;
      document.getElementById('kpi-ai-meta').innerText =
        `${s.pending_reviews ?? 0} pending · ${s.dorms_with_ai ?? 0} dorm AI · ${ai.server_ai_set ? 'server AI on' : 'server AI off'}`;

      document.getElementById('kpi-fines').innerText = `${s.total_unpaid_fines_etb ?? 0} ETB`;
      document.getElementById('kpi-fines-meta').innerText =
        `Paid: ${s.total_paid_fines_etb ?? 0} ETB · ${adminData.current_date || ''}`;

      renderMinimalWorkspace();
    }

    async function initAdminPage() {
      const gate = document.getElementById('admin-login-gate');
      const content = document.getElementById('admin-content');
      const refreshBtn = document.getElementById('admin-refresh-btn');
      const logoutBtn = document.getElementById('admin-logout-btn');
      const keyForm = document.getElementById('admin-key-form');
      const msg = document.getElementById('admin-auth-msg');
      const pill = document.getElementById('admin-status-pill');

      try {
        const res = await fetch('/api/admin/session', {
          credentials: 'same-origin',
          cache: 'no-store'
        });
        const state = await res.json();

        if (state.authenticated && state.is_admin) {
          gate.classList.add('hidden');
          content.classList.remove('hidden');
          refreshBtn.classList.remove('hidden');
          logoutBtn.classList.remove('hidden');
          if (msg) msg.innerText = '';
          await refreshAdminConsole();
          return;
        }

        content.classList.add('hidden');
        refreshBtn.classList.add('hidden');
        gate.classList.remove('hidden');
        pill.innerText = 'LOCKED';

        if (state.authenticated && !state.is_admin) {
          logoutBtn.classList.remove('hidden');
          msg.innerText = `Signed in as Telegram user ${state.user_id}, which is not authorized as ADMIN_ID.`;
        } else {
          logoutBtn.classList.add('hidden');
          if (!state.telegram_login_enabled && !state.admin_key_enabled) {
            msg.innerText = 'No admin sign-in method is configured (set BOT_USERNAME + ADMIN_ID or WEB_ADMIN_KEY).';
          }
        }

        const keyLabel = document.getElementById('admin-key-label');
        const keyInput = document.getElementById('admin-key-input');
        if (state.admin_key_enabled) {
          if (state.admin_key_source === 'bot_token') {
            if (keyLabel) keyLabel.innerText = 'Telegram Bot Token (WEB_ADMIN_KEY is not set on this server)';
            if (keyInput) keyInput.placeholder = 'Paste your Bot Token from @BotFather';
          } else {
            if (keyLabel) keyLabel.innerText = 'Admin Access Key';
            if (keyInput) keyInput.placeholder = 'Enter WEB_ADMIN_KEY';
          }
          keyForm.classList.remove('hidden');
        } else {
          keyForm.classList.add('hidden');
        }
        if (state.telegram_login_enabled) {
          mountAdminTelegramWidget();
        }
      } catch (err) {
        gate.classList.remove('hidden');
        content.classList.add('hidden');
        if (msg) msg.innerText = 'Could not verify admin session.';
      }
    }

    initAdminPage();
  </script>
</body>
</html>
"""

@app.get("/admin", response_class=HTMLResponse)
async def serve_admin_console() -> HTMLResponse:
    """Serve the gated platform administrator console HTML shell."""
    secret, source = _admin_access_key_and_source()
    if secret:
        form_class = ""
        if source == "bot_token":
            key_label = "Telegram Bot Token (WEB_ADMIN_KEY is not set on this server)"
            key_placeholder = "Paste your Bot Token from @BotFather"
        else:
            key_label = "Admin Access Key"
            key_placeholder = "Enter WEB_ADMIN_KEY"
    else:
        form_class = "hidden"
        key_label = "Admin Access Key"
        key_placeholder = "Enter WEB_ADMIN_KEY"
    html = (
        ADMIN_HTML
        .replace("__ADMIN_KEY_FORM_CLASS__", form_class)
        .replace("__ADMIN_KEY_LABEL__", key_label)
        .replace("__ADMIN_KEY_PLACEHOLDER__", key_placeholder)
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})

@app.get("/status", response_class=HTMLResponse)
@app.get("/bot-status", response_class=HTMLResponse)
async def serve_bot_status_page() -> str:
    """Serve a simple, non-private public bot status page."""
    return PUBLIC_STATUS_HTML

@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/", response_class=HTMLResponse)
async def serve_dashboard() -> str:
    """Serve the single-page responsive status dashboard."""
    return DASHBOARD_HTML

def run_web_server(host: str = "0.0.0.0", port: int = 8000) -> None:
    """Entry point for running the dashboard server via uvicorn."""
    uvicorn.run(app, host=host, port=port, log_level="warning")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    run_web_server(port=port)
