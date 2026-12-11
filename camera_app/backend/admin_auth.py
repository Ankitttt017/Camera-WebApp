"""Admin login for Settings & Admin.

Live View and the Event Report stay open to everyone. Anything that changes the setup
(recording rules, storage, cameras, plants/lines/machines, PLC monitor) needs the admin
token from POST /admin/login, sent back in the X-Admin-Token header.

Username and password come from ADMIN_USERNAME / ADMIN_PASSWORD in camera_app/.env;
without them the defaults below are used (the password is kept here only as a hash).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

DEFAULT_ADMIN_USERNAME = 'Rico'
DEFAULT_ADMIN_PASSWORD_SHA256 = 'a6ff231339fd3098a4cb1b365c83386806f1b9944acfb08b97a0945b16c62057'
SESSION_SECONDS = 8 * 3600  # one shift
MAX_FAILED_TRIES = 5
LOCKOUT_SECONDS = 5 * 60
TOKEN_HEADER = 'x-admin-token'

_sessions: dict[str, float] = {}
_failed: dict[str, list[float]] = {}
_lock = threading.Lock()

# (method, path pattern) that need the admin token. GETs stay open: the pages need them to show data.
_PROTECTED = [
    (('POST',), re.compile(r'^/settings/?$')),
    (('POST', 'PUT', 'DELETE'), re.compile(r'^/api/hierarchy/(plants|departments|lines|machines|cameras)(/.*)?$')),
    (('POST',), re.compile(r'^/api/hierarchy/test-(camera|plc)/?$')),
    (('POST',), re.compile(r'^/plc-monitor/(start|stop)/?$')),
    (('POST',), re.compile(r'^/plc-test/?$')),
]


def needs_admin(method: str, path: str) -> bool:
    method = method.upper()
    return any(method in methods and pattern.match(path) for methods, pattern in _PROTECTED)


def _check_credentials(username: str, password: str) -> bool:
    expected_user = os.getenv('ADMIN_USERNAME', '').strip() or DEFAULT_ADMIN_USERNAME
    env_password = os.getenv('ADMIN_PASSWORD', '')
    user_ok = hmac.compare_digest(username.strip().lower().encode(), expected_user.lower().encode())
    if env_password:
        pass_ok = hmac.compare_digest(password.encode(), env_password.encode())
    else:
        given = hashlib.sha256(password.encode()).hexdigest()
        pass_ok = hmac.compare_digest(given, DEFAULT_ADMIN_PASSWORD_SHA256)
    return user_ok and pass_ok


def token_valid(token: str | None) -> bool:
    if not token:
        return False
    now = time.time()
    with _lock:
        expires = _sessions.get(token)
        if expires is None:
            return False
        if expires < now:
            _sessions.pop(token, None)
            return False
        return True


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get('x-forwarded-for', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.client.host if request.client else 'unknown'


class AdminAuthMiddleware:
    """Refuses setup changes without a valid admin token. Add it before CORSMiddleware so the
    refusal still carries CORS headers and the page can read the message."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') == 'http' and needs_admin(scope.get('method', ''), scope.get('path', '')):
            token = None
            for name, value in scope.get('headers', []):
                if name.decode('latin-1').lower() == TOKEN_HEADER:
                    token = value.decode('latin-1').strip()
                    break
            if not token_valid(token):
                body = json.dumps({'detail': 'Admin login needed. Open Settings & Admin and log in again.', 'code': 'admin_login_required'}).encode()
                await send({'type': 'http.response.start', 'status': 401, 'headers': [
                    (b'content-type', b'application/json'),
                    (b'content-length', str(len(body)).encode()),
                ]})
                await send({'type': 'http.response.body', 'body': body})
                return
        await self.app(scope, receive, send)


class LoginRequest(BaseModel):
    username: str = ''
    password: str = ''


router = APIRouter(prefix='/admin', tags=['Admin'])


@router.post('/login')
def admin_login(payload: LoginRequest, request: Request):
    ip = _client_ip(request)
    now = time.time()
    with _lock:
        recent = [t for t in _failed.get(ip, []) if now - t < LOCKOUT_SECONDS]
        _failed[ip] = recent
        if len(recent) >= MAX_FAILED_TRIES:
            wait = int(LOCKOUT_SECONDS - (now - recent[0])) + 1
            raise HTTPException(status_code=429, detail=f'Too many wrong tries. Try again in {max(1, wait // 60)} min.')
    if not _check_credentials(payload.username, payload.password):
        with _lock:
            _failed.setdefault(ip, []).append(now)
            left = MAX_FAILED_TRIES - len(_failed[ip])
        hint = f' {left} {"try" if left == 1 else "tries"} left.' if 0 < left < MAX_FAILED_TRIES else ''
        raise HTTPException(status_code=401, detail=f'Wrong username or password.{hint}')
    token = secrets.token_urlsafe(32)
    with _lock:
        _failed.pop(ip, None)
        # drop expired sessions so the table does not grow
        for old in [t for t, exp in _sessions.items() if exp < now]:
            _sessions.pop(old, None)
        _sessions[token] = now + SESSION_SECONDS
    return {'token': token, 'expires_in': SESSION_SECONDS}


@router.get('/check')
def admin_check(request: Request):
    return {'ok': token_valid(request.headers.get(TOKEN_HEADER))}


@router.post('/logout')
def admin_logout(request: Request):
    token = request.headers.get(TOKEN_HEADER)
    if token:
        with _lock:
            _sessions.pop(token, None)
    return {'ok': True}
