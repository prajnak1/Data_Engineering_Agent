from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)

from workflow import analyze_with_agents

ALLOWED = {".csv", ".db", ".sqlite", ".sqlite3"}
MAX_BYTES = 20 * 1024 * 1024
TOKEN_COOKIE = "cleardata_session"
CSRF_COOKIE = "cleardata_csrf"
TOKEN_TTL_SECONDS = 8 * 60 * 60
TOKEN_ISSUER = "cleardata-local"
app = FastAPI(title="ClearData Multi-Agent Quality Workbench")
login_attempts: dict[str, list[float]] = defaultdict(list)


class LoginRequest(BaseModel):
    username: str
    password: str


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _jwt_secret() -> bytes:
    secret = os.getenv("JWT_SECRET", "").encode("utf-8")
    if len(secret) < 32:
        raise HTTPException(503, "JWT_SECRET must be configured with at least 32 characters.")
    return secret


def _auth_is_configured() -> bool:
    return bool(os.getenv("APP_USERNAME") and os.getenv("APP_PASSWORD") and len(os.getenv("JWT_SECRET", "")) >= 32)


def _issue_token(username: str) -> tuple[str, str]:
    now = int(time.time())
    csrf = secrets.token_urlsafe(32)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"sub": username, "iss": TOKEN_ISSUER, "iat": now, "exp": now + TOKEN_TTL_SECONDS, "csrf": csrf}
    signing_input = f"{_b64encode(json.dumps(header, separators=(',', ':')).encode())}.{_b64encode(json.dumps(payload, separators=(',', ':')).encode())}"
    signature = hmac.new(_jwt_secret(), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64encode(signature)}", csrf


def _decode_token(token: str) -> dict:
    try:
        header_part, payload_part, signature_part = token.split(".")
        signing_input = f"{header_part}.{payload_part}"
        expected = hmac.new(_jwt_secret(), signing_input.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64decode(signature_part)):
            raise ValueError("bad signature")
        header = json.loads(_b64decode(header_part))
        claims = json.loads(_b64decode(payload_part))
        now = int(time.time())
        if header != {"alg": "HS256", "typ": "JWT"}:
            raise ValueError("bad algorithm")
        if claims.get("iss") != TOKEN_ISSUER or not isinstance(claims.get("sub"), str):
            raise ValueError("bad issuer or subject")
        if not isinstance(claims.get("exp"), int) or claims["exp"] <= now:
            raise ValueError("expired")
        if not isinstance(claims.get("iat"), int) or claims["iat"] > now + 30:
            raise ValueError("bad issued-at")
        if not isinstance(claims.get("csrf"), str):
            raise ValueError("missing CSRF claim")
        return claims
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(401, "Login required or session expired.") from exc


def _authenticated_claims(request: Request) -> dict:
    token = request.cookies.get(TOKEN_COOKIE)
    if not token:
        raise HTTPException(401, "Login required.")
    return _decode_token(token)


def _require_csrf(request: Request, claims: dict) -> None:
    cookie_value = request.cookies.get(CSRF_COOKIE, "")
    header_value = request.headers.get("x-csrf-token", "")
    if not cookie_value or not header_value:
        raise HTTPException(403, "CSRF token missing.")
    if not hmac.compare_digest(cookie_value, claims["csrf"]) or not hmac.compare_digest(header_value, claims["csrf"]):
        raise HTTPException(403, "CSRF token invalid.")


def _check_login_rate_limit(request: Request) -> str:
    key = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = [stamp for stamp in login_attempts[key] if now - stamp < 600]
    login_attempts[key] = attempts
    if len(attempts) >= 5:
        raise HTTPException(429, "Too many failed login attempts. Try again in ten minutes.")
    return key


@app.get("/")
async def home():
    return FileResponse(ROOT / "index.html")


@app.get("/api/auth/status")
async def auth_status():
    return {"configured": _auth_is_configured()}


@app.post("/api/login")
async def login(body: LoginRequest, request: Request):
    if not _auth_is_configured():
        raise HTTPException(503, "Configure APP_USERNAME, APP_PASSWORD, and a 32+ character JWT_SECRET before logging in.")
    ip = _check_login_rate_limit(request)
    username = os.environ["APP_USERNAME"]
    password = os.environ["APP_PASSWORD"]
    username_ok = hmac.compare_digest(body.username.encode(), username.encode())
    password_ok = hmac.compare_digest(body.password.encode(), password.encode())
    if not (username_ok and password_ok):
        login_attempts[ip].append(time.time())
        raise HTTPException(401, "Incorrect username or password.")
    login_attempts.pop(ip, None)
    token, csrf = _issue_token(username)
    response = JSONResponse({"authenticated": True, "username": username})
    cookie_secure = os.getenv("COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
    response.set_cookie(TOKEN_COOKIE, token, max_age=TOKEN_TTL_SECONDS, httponly=True, secure=cookie_secure, samesite="strict", path="/")
    response.set_cookie(CSRF_COOKIE, csrf, max_age=TOKEN_TTL_SECONDS, httponly=False, secure=cookie_secure, samesite="strict", path="/")
    return response


@app.get("/api/me")
async def current_user(request: Request):
    claims = _authenticated_claims(request)
    return {"authenticated": True, "username": claims["sub"]}


@app.post("/api/logout")
async def logout(request: Request):
    claims = _authenticated_claims(request)
    _require_csrf(request, claims)
    response = JSONResponse({"authenticated": False})
    cookie_secure = os.getenv("COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
    response.delete_cookie(TOKEN_COOKIE, path="/", httponly=True, secure=cookie_secure, samesite="strict")
    response.delete_cookie(CSRF_COOKIE, path="/", httponly=False, secure=cookie_secure, samesite="strict")
    return response


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.post("/api/analyze")
async def analyze(request: Request, file: UploadFile = File(...)):
    claims = _authenticated_claims(request)
    _require_csrf(request, claims)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED:
        raise HTTPException(415, "Upload a CSV or SQLite database (.db, .sqlite, .sqlite3).")
    content = await file.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "File exceeds 20 MB.")
    try:
        with tempfile.TemporaryDirectory(prefix="cleardata-") as folder:
            source = Path(folder) / f"dataset{suffix}"
            source.write_bytes(content)
            return await analyze_with_agents(source)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"Analysis failed: {type(exc).__name__}: {exc}") from exc


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=int(os.getenv("PORT", "8000")), reload=False)
