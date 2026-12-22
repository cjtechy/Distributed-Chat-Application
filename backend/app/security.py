import hashlib
import hmac
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import HTTPException, Request, Response
from redis.exceptions import RedisError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

SECRET_KEY = os.getenv("SECRET_KEY", "")
SESSION_COOKIE = "dc_session"
ADMIN_COOKIE = "dc_admin_session"
ADMIN_SESSION_SECONDS = 3600
MIN_SECRET_BYTES = 32
MESSAGE_MAX_LENGTH = 4000


def secret_bytes() -> bytes:
    return SECRET_KEY.encode("utf-8")


def validate_secret_key() -> None:
    key = SECRET_KEY.strip()
    if not key or key == "change-me-in-production":
        raise RuntimeError(
            "SECRET_KEY is missing or still the example value. "
            "Set a random string of at least 32 characters in backend/.env"
        )
    if len(key.encode("utf-8")) < MIN_SECRET_BYTES:
        raise RuntimeError(
            f"SECRET_KEY must be at least {MIN_SECRET_BYTES} bytes "
            "(RFC 7518 HS256). Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )


def sign_bus_payload(message: dict) -> str:
    data = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    sig = hmac.new(secret_bytes(), data.encode("utf-8"), hashlib.sha256).hexdigest()
    return json.dumps({"sig": sig, "data": data}, separators=(",", ":"))


def verify_bus_payload(raw) -> dict | None:
    try:
        envelope = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(envelope, dict):
        return None
    sig = envelope.get("sig")
    data = envelope.get("data")
    if not isinstance(sig, str) or not isinstance(data, str):
        return None
    expected = hmac.new(secret_bytes(), data.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def set_session_cookie(response: Response, token: str) -> None:
    secure = os.getenv("COOKIE_SECURE", "").lower() in {"1", "true", "yes"}
    max_age = int(os.getenv("JWT_EXPIRE_HOURS", "24")) * 3600
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=max_age,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def set_admin_cookie(response: Response, token: str, request: Request) -> None:
    secure = request.url.scheme == "https" or os.getenv("COOKIE_SECURE", "1").lower() in {"1", "true", "yes"}
    same_site = "none" if secure and os.getenv("ADMIN_COOKIE_CROSS_SITE") == "1" else "lax"
    response.set_cookie(
        ADMIN_COOKIE, token, max_age=ADMIN_SESSION_SECONDS, httponly=True,
        secure=secure, samesite=same_site, path="/v1",
    )


def clear_admin_cookie(response: Response) -> None:
    response.delete_cookie(ADMIN_COOKIE, path="/v1")


class RequestBodyLimit:
    def __init__(self, app: ASGIApp, *, audio_limit: int, json_limit: int):
        self.app = app
        self.audio_limit = audio_limit
        self.json_limit = json_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            await self.app(scope, receive, send)
            return
        limit = self.audio_limit if scope["path"] == "/v1/transcribe" else self.json_limit
        body = bytearray()
        headers = dict(scope["headers"])
        try:
            declared_size = int(headers.get(b"content-length", b"0"))
        except ValueError:
            await JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)(scope, receive, send)
            return
        # Bound the stream before FastAPI parses JSON or multipart form data.
        while declared_size <= limit:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            chunk = event.get("body", b"")
            if len(body) + len(chunk) > limit:
                break
            body.extend(chunk)
            if not event.get("more_body"):
                async def replay():
                    nonlocal body
                    if body is None:
                        return await receive()
                    payload = bytes(body)
                    body = None
                    return {"type": "http.request", "body": payload, "more_body": False}

                await self.app(scope, replay, send)
                return
        await JSONResponse({"detail": "Request body is too large."}, status_code=413)(scope, receive, send)


class RateLimiter:
    async def check(self, request: Request, bucket: str, limit: int, window_s: int, subject: str | None = None) -> None:
        if os.getenv("AUTH_RATE_LIMIT", "1").lower() in {"0", "false", "off", "no"}:
            return
        ip = request.client.host if request.client else "unknown"
        loopback = ip in {"127.0.0.1", "::1", "localhost"}
        if loopback and os.getenv("AUTH_RATE_LIMIT_LOCAL", "1").lower() in {"0", "false", "off", "no"}:
            return
        from app.redis import redis_client

        key = f"chat:rate:{bucket}:" + (f"user:{subject}" if subject else f"ip:{ip}")
        try:
            hits, ttl = await redis_client.eval(
                """
                local count = redis.call('INCR', KEYS[1])
                if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
                return {count, redis.call('TTL', KEYS[1])}
                """,
                1, key, window_s,
            )
        except RedisError as exc:
            raise HTTPException(status_code=503, detail="Service temporarily unavailable.") from exc
        if hits > limit:
            raise HTTPException(
                status_code=429, detail="Too many attempts. Try again shortly.",
                headers={"Retry-After": str(max(1, ttl))},
            )


rate_limiter = RateLimiter()
