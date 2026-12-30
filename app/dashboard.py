"""Password-protected read-only dashboard for stored WhatsApp chats."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app import config
from app import dashboard_ui as ui
from app.store import get_conversation_log

log = logging.getLogger("bridge.dashboard")

router = APIRouter()

COOKIE_NAME = "dashboard_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 8

_login_failures: dict[str, list[float]] = {}


def session_secret() -> str:
    if config.DASHBOARD_SESSION_SECRET:
        return config.DASHBOARD_SESSION_SECRET
    if config.DASHBOARD_PASSWORD:
        return hashlib.sha256(f"dashboard:{config.DASHBOARD_PASSWORD}".encode()).hexdigest()
    return ""


def sign_session(secret: str, expires_at: int) -> str:
    payload = str(expires_at)
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def session_valid(secret: str, value: str | None) -> bool:
    if not secret or not value or "." not in value:
        return False
    payload, signature = value.rsplit(".", 1)
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if len(signature) != len(expected) or not hmac.compare_digest(signature, expected):
        return False
    try:
        expires_at = int(payload)
    except ValueError:
        return False
    return expires_at > time.time()


def password_matches(given: str, expected: str) -> bool:
    if not expected:
        return False
    left = hashlib.sha256(given.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip() or "unknown"
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _too_many_failures(ip: str) -> bool:
    now = time.time()
    recent = [stamp for stamp in _login_failures.get(ip, []) if now - stamp < LOGIN_WINDOW_SECONDS]
    _login_failures[ip] = recent
    return len(recent) >= LOGIN_MAX_FAILURES


def _record_failure(ip: str) -> None:
    _login_failures.setdefault(ip, []).append(time.time())


def _cookie_secure(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if forwarded:
        return forwarded == "https"
    return request.url.scheme == "https"


def _configured() -> bool:
    return bool(config.DASHBOARD_PASSWORD)


def _authenticated(request: Request) -> bool:
    return session_valid(session_secret(), request.cookies.get(COOKIE_NAME))


def _not_configured() -> HTMLResponse:
    return HTMLResponse(ui.unavailable_page(), status_code=503)


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/dashboard/login", status_code=303)


def _set_session_cookie(response: Response, request: Request) -> None:
    expires_at = int(time.time()) + SESSION_TTL_SECONDS
    response.set_cookie(
        COOKIE_NAME,
        sign_session(session_secret(), expires_at),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="lax",
        path="/dashboard",
    )


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_home(request: Request) -> Response:
    if not _configured():
        return _not_configured()
    if not _authenticated(request):
        return _login_redirect()
    return HTMLResponse(ui.app_page())


@router.get("/dashboard/login", response_class=HTMLResponse)
async def dashboard_login_form(request: Request) -> Response:
    if not _configured():
        return _not_configured()
    if _authenticated(request):
        return RedirectResponse("/dashboard", status_code=303)
    return HTMLResponse(ui.login_page())


@router.post("/dashboard/login")
async def dashboard_login(request: Request, password: str = Form("")) -> Response:
    if not _configured():
        return _not_configured()
    ip = _client_ip(request)
    if _too_many_failures(ip):
        return HTMLResponse(ui.login_page("Too many attempts. Try again later."), status_code=429)
    if not password_matches(password, config.DASHBOARD_PASSWORD):
        _record_failure(ip)
        return HTMLResponse(ui.login_page("Wrong password."), status_code=401)
    response = RedirectResponse("/dashboard", status_code=303)
    _set_session_cookie(response, request)
    return response


@router.post("/dashboard/logout")
async def dashboard_logout() -> Response:
    response = RedirectResponse("/dashboard/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/dashboard")
    return response


@router.get("/dashboard/api/chats")
async def dashboard_chats(request: Request, q: str = "") -> Response:
    if not _configured():
        return JSONResponse({"error": "unavailable"}, status_code=503)
    if not _authenticated(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    rows = await get_conversation_log().list_conversations(q)
    return JSONResponse(ui.chats_payload(rows))


@router.get("/dashboard/api/chats/{phone}")
async def dashboard_thread(request: Request, phone: str) -> Response:
    if not _configured():
        return JSONResponse({"error": "unavailable"}, status_code=503)
    if not _authenticated(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    messages = await get_conversation_log().get_messages(phone)
    return JSONResponse({"html": ui.thread_html(messages)})


@router.get("/dashboard/media/{media_path:path}")
async def dashboard_media(request: Request, media_path: str) -> Response:
    if not _configured():
        return Response(status_code=503)
    if not _authenticated(request):
        return Response(status_code=401)
    loaded = await get_conversation_log().load_media(media_path)
    if loaded is None:
        return Response(status_code=404)
    content, mime = loaded
    return Response(content=content, media_type=mime)
