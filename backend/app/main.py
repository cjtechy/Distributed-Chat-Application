import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import sys
from contextlib import asynccontextmanager
from uuid import UUID
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from dotenv import load_dotenv
from fastapi import APIRouter, Cookie, Depends, FastAPI, File, Header, HTTPException, Path, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from psycopg.errors import ForeignKeyViolation
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.auth import (
    create_access_token,
    decode_access_token,
    hash_password,
    is_guest_username,
    verify_password,
)
from app.captcha import create_captcha, require_captcha
from app.country import lookup_country, open_country_database
from app.database import (
    GUEST_IDLE_SECONDS,
    cancel_stranger_search,
    chat_feedback_totals,
    close_pool,
    community_stats,
    create_group,
    create_admin_session,
    create_or_get_guest,
    delete_admin_session,
    delete_member,
    delete_message,
    delete_message_by_id,
    end_direct_chat,
    expire_guest_accounts,
    expire_idle_chats,
    get_active_chat_activity,
    get_admin_session,
    get_group,
    get_message_by_id,
    get_or_create_direct_chat,
    get_recent_messages,
    get_user_by_username,
    guest_seconds_remaining,
    is_group_member,
    list_active_chats,
    list_direct_chats,
    list_encryption_devices,
    list_chat_feedback_comments,
    list_groups,
    list_group_memberships,
    list_group_usernames,
    list_people,
    add_group_member,
    mark_group_read,
    mark_messages_delivered,
    mark_messages_viewed,
    mark_delivered_for_recipient,
    list_members,
    open_pool,
    postgres_status,
    record_terms_acceptance,
    register_encryption_device,
    release_expired_chats,
    release_guest_usernames,
    sanitize_postgres_error,
    save_chat_feedback,
    save_chat_feedback_comment,
    search_stranger,
    set_member_admin,
    set_video_calls_enabled,
    start_call_log,
    touch_chat,
    touch_guest,
    unread_inbox,
    update_admin_password,
    update_call_log,
    update_message,
    update_user_email,
    video_calls_enabled,
)
from app.message_writer import message_writer
from app.models import (
    AdminPasswordRequest,
    AdminRoleRequest,
    AdminSessionResponse,
    AuthResponse,
    CallSignalRequest,
    ChatFeedbackRequest,
    ChatFeedbackTextRequest,
    ChatMessage,
    CreateGroupRequest,
    DirectChatRequest,
    ENCRYPTED_MESSAGE_PREFIX,
    EncryptionDeviceRequest,
    GuestSessionRequest,
    EmailUpdateRequest,
    LoginRequest,
    StrangerSearchRequest,
    UpdateMessageRequest,
    VideoCallsSettingsRequest,
)
from app.redis import (
    add_group_member_cache,
    apply_peer_presence,
    apply_presence,
    begin_call,
    call_reference,
    clear_expired_chat,
    clear_expired_guest,
    count_active_users,
    get_global_online_users,
    get_online_users,
    invalidate_username_cache,
    issue_ws_ticket,
    heartbeat_app,
    mark_app_offline,
    presence_for,
    publish_message,
    redis_client,
    redis_status,
    get_call_ring,
    get_call_busy,
    get_call_session,
    clear_call_ring,
    set_call_busy,
    clear_call_busy_if,
    set_group_live_call,
    set_guest_lease,
    get_group_live_call,
    clear_group_live_call,
    end_call,
    update_call_participant,
    start_inbound_subscriber,
    sync_group_membership,
    touch_last_seen,
)
from app.security import (
    ADMIN_COOKIE,
    ADMIN_SESSION_SECONDS,
    MESSAGE_MAX_LENGTH,
    RequestBodyLimit,
    SESSION_COOKIE,
    clear_session_cookie,
    clear_admin_cookie,
    rate_limiter,
    set_session_cookie,
    set_admin_cookie,
    validate_secret_key,
)
from app.transcribe import MAX_AUDIO_BYTES, TranscriptionError, transcribe_audio
from app.webrtc import CALL_SIGNAL_TYPES, ice_servers, sdp_has_video, webrtc_mode
from app import sfu as webrtc_sfu

load_dotenv(".env", override=True)

inbound_task: asyncio.Task | None = None
db_startup_error: str | None = None


def _cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return [
            "http://127.0.0.1:5500",
            "http://localhost:5500",
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://127.0.0.1",
            "http://localhost",
        ]
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


async def get_guest_identity(
    request: Request,
    authorization: str | None = Header(default=None),
    dc_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> tuple[str, int]:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif dc_session:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if not request.headers.get("origin"):
                raise HTTPException(status_code=403, detail="Request origin required.")
            check_request_origin(request)
        token = dc_session
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    identity = decode_access_token(token)
    if not identity:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    username, guest_id = identity
    if guest_id is None:
        raise HTTPException(status_code=401, detail="This guest account has expired.")
    return username, guest_id


async def get_current_user(request: Request, identity: tuple[str, int] = Depends(get_guest_identity)) -> str:
    username, guest_id = identity
    if not await guest_seconds_remaining(username, guest_id):
        raise HTTPException(status_code=401, detail="This guest account has expired.")
    request.state.guest_id = guest_id
    return username


def check_request_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}" and origin not in _cors:
        raise HTTPException(status_code=403, detail="This origin is not allowed.")


async def get_current_admin(request: Request, session: str | None = Cookie(default=None, alias=ADMIN_COOKIE)) -> dict:
    if not session or len(session) > 64:
        raise HTTPException(status_code=401, detail="Admin sign-in required.")
    token_hash = hashlib.sha256(session.encode()).hexdigest()
    admin = await get_admin_session(token_hash)
    if not admin:
        raise HTTPException(status_code=401, detail="Admin session expired.")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        check_request_origin(request)
        csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf.isascii() or not hmac.compare_digest(csrf, admin["csrf_token"]):
            raise HTTPException(status_code=403, detail="Admin request verification failed.")
    request.state.admin_session = token_hash
    return admin


@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_startup_error, inbound_task

    validate_secret_key()
    app.state.country_database = open_country_database()
    db_startup_error = None
    expiry_task = None
    try:
        await open_pool()
        last_redis_error = None
        for attempt in range(30):
            try:
                await redis_client.ping()
                last_redis_error = None
                break
            except Exception as exc:
                last_redis_error = exc
                await asyncio.sleep(2)
        if last_redis_error is not None:
            raise last_redis_error
        await sync_group_membership(await list_group_memberships())
        await message_writer.start()
        inbound_task = asyncio.create_task(
            start_inbound_subscriber(handle_erlang_inbound),
            name="redis-inbound-subscriber",
        )
        expiry_task = asyncio.create_task(cleanup_expired_data(), name="chat-and-guest-expiry")
    except Exception as exc:
        db_startup_error = sanitize_postgres_error(str(exc))
    yield
    if app.state.country_database is not None:
        app.state.country_database.close()
    if expiry_task:
        expiry_task.cancel()
        try:
            await expiry_task
        except asyncio.CancelledError:
            pass
    if inbound_task:
        inbound_task.cancel()
        try:
            await inbound_task
        except asyncio.CancelledError:
            pass
    await message_writer.stop()
    await webrtc_sfu.close_all()
    await close_pool()


async def cleanup_expired_data() -> None:
    while True:
        try:
            await expire_idle_chats()
            await release_expired_chats(clear_expired_chat)
        except Exception:
            logging.getLogger(__name__).exception("Could not expire idle chats")
        try:
            await expire_guest_accounts()
            await release_guest_usernames(clear_expired_guest)
        except Exception:
            logging.getLogger(__name__).exception("Could not release expired guest usernames")
        if webrtc_sfu.AIORTC_AVAILABLE and webrtc_mode() == "sfu":
            try:
                if not await video_calls_enabled():
                    await webrtc_sfu.close_video_calls()
            except Exception:
                logging.getLogger(__name__).exception("Could not apply the video call policy")
        await asyncio.sleep(5)


def parse_group_id(raw) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        group_id = int(raw)
    except ValueError:
        return None
    return group_id if group_id > 0 else None


async def require_group_member(username: str, group_id: int) -> None:
    if not await is_group_member(group_id, username):
        raise HTTPException(status_code=403, detail="You are not a member of this group")


async def handle_erlang_inbound(data: dict) -> None:
    """Persist chat text published by the Erlang messaging node."""
    username = data.get("username")
    if not isinstance(username, str) or not username:
        return
    if is_guest_username(username):
        guest_id = data.get("guest_id")
        if type(guest_id) is not int or not await guest_seconds_remaining(username, guest_id):
            return
    group_id = parse_group_id(data.get("group_id"))
    if group_id is None:
        return
    if data.get("type") == "typing":
        await publish_message({"type": "typing", "username": username, "group_id": group_id})
        return
    if data.get("type") in {"viewed", "delivered"}:
        raw_ids = data.get("ids")
        if not isinstance(raw_ids, list):
            raw_ids = [data.get("id")] if data.get("id") is not None else []
        if data.get("type") == "viewed":
            changed = await mark_messages_viewed(username, raw_ids)
        else:
            changed = await mark_messages_delivered(username, raw_ids)
        if changed:
            await publish_message({"type": data["type"], "ids": changed, "group_id": group_id})
        return
    try:
        chat_message = ChatMessage.model_validate({"message": data.get("message")})
    except ValidationError:
        return
    try:
        saved = await message_writer.save(username, chat_message.message, group_id)
    except ForeignKeyViolation:
        return
    others = [name for name in await list_group_usernames(group_id) if name != username]
    if others:
        lookup = await presence_for(others)
        if any(lookup.get(name, {}).get("online") for name in others):
            changed = await mark_messages_delivered(others[0], [saved["id"]])
            if changed:
                saved = {**saved, "delivered": True}
    await publish_message(saved)


app = FastAPI(title="Distributed Chat Application", lifespan=lifespan)
app.add_middleware(RequestBodyLimit, audio_limit=MAX_AUDIO_BYTES + 64 * 1024, json_limit=1_100_000)

_cors = _cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors,
    allow_credentials=_cors != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def database_offline_detail() -> str:
    return "Service temporarily unavailable."


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.url.path.startswith("/v1") and request.url.path not in {"/v1/health", "/v1/status"}:
        if db_startup_error:
            return JSONResponse(status_code=503, content={"detail": database_offline_detail()})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(self), microphone=(self), geolocation=()"
    if request.url.path.startswith("/v1"):
        response.headers["Cache-Control"] = "no-store"
        # Chrome/Edge "Private Network Access" gate for requests from HTTPS
        # origins to private/loopback targets (e.g. 127.0.0.1:8000).
        # This is separate from classic CORS and must be explicitly allowed.
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response

api_v1 = APIRouter(prefix="/v1")


@app.get("/")
async def landing():
    if db_startup_error:
        return {"message": database_offline_detail()}
    return {"message": "api server running"}


@app.get("/index.html")
async def landing_html():
    return await landing()


@api_v1.get("/captcha")
async def captcha_challenge(request: Request):
    await rate_limiter.check(request, "captcha", 30, 60)
    return await create_captcha()


async def sign_in_admin(response: Response, request: Request, user_id: int, password_hash: str) -> str:
    session = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    digest = hashlib.sha256(session.encode()).hexdigest()
    if not await create_admin_session(user_id, password_hash, digest, csrf, ADMIN_SESSION_SECONDS):
        raise HTTPException(status_code=401, detail="Admin sign-in failed. Try again.")
    set_admin_cookie(response, session, request)
    return csrf


@api_v1.post("/login", response_model=AdminSessionResponse)
async def login(payload: LoginRequest, request: Request, response: Response):
    check_request_origin(request)
    await rate_limiter.check(request, "login", 10, 60)
    await rate_limiter.check(request, "login-account", 10, 60, subject=payload.username[:128])
    await require_captcha(payload.captcha_id, payload.captcha_answer)
    user = await get_user_by_username(payload.username)
    if not user or not user["is_admin"] or len(payload.password.encode()) > 72 or not await asyncio.to_thread(
        verify_password, payload.password, user["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Invalid admin username or password")
    if user["guest_last_active"] is not None:
        await record_guest_activity(user["username"], user["id"])
    csrf = await sign_in_admin(response, request, user["id"], user["password_hash"])
    return {"username": user["username"], "csrf_token": csrf}


@api_v1.post("/guest", response_model=AuthResponse)
async def guest_session(payload: GuestSessionRequest, request: Request, response: Response):
    await rate_limiter.check(request, "guest", 5, 60)
    await require_captcha(payload.captcha_id, payload.captcha_answer)
    if payload.username is None:
        claim = hashlib.sha256(payload.secret.encode("ascii")).hexdigest()
        candidate_hash = await asyncio.to_thread(hash_password, payload.secret)
        guest_id, username, password_hash, is_admin = await create_or_get_guest(claim, candidate_hash)
    else:
        user = await get_user_by_username(payload.username)
        if not user or user["guest_last_active"] is None:
            raise HTTPException(status_code=401, detail="This guest account has expired.")
        guest_id, username, password_hash, is_admin = user["id"], user["username"], user["password_hash"], user["is_admin"]
    if not await asyncio.to_thread(verify_password, payload.secret, password_hash):
        raise HTTPException(status_code=401, detail="This guest account could not be accessed from this browser.")
    await accept_terms(guest_id, payload.accepted_terms_version)
    if is_admin:
        check_request_origin(request)
        await sign_in_admin(response, request, guest_id, password_hash)
    return await issue_auth_session(response, username, is_admin=is_admin, guest_id=guest_id)


async def accept_terms(user_id: int, version: str) -> None:
    if not await record_terms_acceptance(user_id, version):
        raise HTTPException(status_code=401, detail="This account is no longer available.")


async def issue_auth_session(
    response: Response, username: str, *, is_admin: bool, guest_id: int | None = None
) -> AuthResponse:
    if guest_id is not None:
        await record_guest_activity(username, guest_id)
    token = create_access_token(username, guest_id, is_admin=is_admin)
    set_session_cookie(response, token)
    await touch_last_seen(username)
    return AuthResponse(access_token=token, username=username, is_admin=is_admin)


async def record_guest_activity(username: str, guest_id: int) -> None:
    if not await touch_guest(username, guest_id):
        raise HTTPException(status_code=401, detail="This guest account has expired.")
    await set_guest_lease(username, guest_id, GUEST_IDLE_SECONDS)


@api_v1.post("/guest/activity")
async def guest_activity(request: Request, username: str = Depends(get_current_user)):
    if request.state.guest_id is not None:
        await record_guest_activity(username, request.state.guest_id)
    return {"ok": True}


@api_v1.post("/logout")
async def logout(
    request: Request, response: Response, username: str = Depends(get_current_user),
    admin_cookie: str | None = Cookie(default=None, alias=ADMIN_COOKIE),
):
    if admin_cookie:
        check_request_origin(request)
        if len(admin_cookie) <= 64:
            await delete_admin_session(hashlib.sha256(admin_cookie.encode()).hexdigest())
        clear_admin_cookie(response)
    await mark_app_offline(username)
    clear_session_cookie(response)
    return {"ok": True}


@api_v1.get("/ws-ticket")
async def ws_ticket(
    request: Request,
    username: str = Depends(get_current_user),
    group_id: int = Query(gt=0, le=2147483647),
):
    guest_id = request.state.guest_id
    await require_group_member(username, group_id)
    seconds = await guest_seconds_remaining(username, guest_id)
    if not seconds:
        raise HTTPException(status_code=401, detail="This guest account has expired.")
    await set_guest_lease(username, guest_id, seconds)
    ticket = await issue_ws_ticket(username, guest_id, group_id)
    await touch_last_seen(username)
    return {"ticket": ticket, "expires_in": 30}


@api_v1.post("/transcribe")
async def transcribe(
    request: Request,
    file: UploadFile = File(...),
    language: str | None = Query(default=None, max_length=16),
    username: str = Depends(get_current_user),
):
    await rate_limiter.check(request, "transcribe", 20, 60)
    content_type = (file.content_type or "").lower()
    if content_type and not (
        content_type.startswith("audio/")
        or content_type in {"application/octet-stream", "application/wav", "audio/wav", "audio/wave", "audio/x-wav"}
    ):
        raise HTTPException(status_code=422, detail="Upload an audio recording.")

    await rate_limiter.check(request, "transcribe-account", 12, 60, subject=username)
    data = await file.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio file is too large.")
    try:
        text = await transcribe_audio(data, file.filename or "voice.wav", language)
    except TranscriptionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if len(text) > MESSAGE_MAX_LENGTH:
        text = text[:MESSAGE_MAX_LENGTH]

    return {"text": text, "username": username}


@api_v1.get("/webrtc/ice")
async def webrtc_ice(username: str = Depends(get_current_user)):
    return {
        "iceServers": ice_servers(),
        "mode": webrtc_mode() if webrtc_sfu.AIORTC_AVAILABLE else "p2p",
        "sfu": webrtc_sfu.AIORTC_AVAILABLE,
        "video_calls_enabled": await video_calls_enabled(),
    }


async def publish_call_log(event: dict, *, is_direct: bool, timed_out: bool) -> None:
    signal_type = event["type"]
    group_id, call_id, username = event["group_id"], event["call_id"], event["username"]
    try:
        if signal_type == "call_invite":
            entry = await start_call_log(group_id, call_id, username, event.get("media", "video"))
        else:
            if signal_type == "call_accept":
                status = "answered"
            elif signal_type == "call_reject" and is_direct:
                status = "missed" if timed_out else "declined"
            elif signal_type == "call_hangup" and (is_direct or event.get("scope") == "all"):
                status = "ended"
            else:
                return
            entry = await update_call_log(
                group_id, call_id, username, status, is_direct=is_direct, timed_out=timed_out
            )
        if entry:
            await publish_message(entry)
    except Exception:
        logging.getLogger(__name__).exception("Could not update the chat call log")


async def require_call_participant(group_id: int, call_id: str, username: str) -> dict[str, str]:
    await require_group_member(username, group_id)
    call = await get_call_session(group_id, call_id, username)
    if not call or f"joined:{username}" not in call:
        raise HTTPException(status_code=403, detail="Active call participation required.")
    return call


@api_v1.post("/webrtc/signal")
async def webrtc_signal(payload: CallSignalRequest, request: Request, username: str = Depends(get_current_user)):
    await rate_limiter.check(request, "webrtc-signal", 600, 60)
    await rate_limiter.check(request, "webrtc-signal-account", 300, 60, subject=username)
    signal_type, group_id, call_id = payload.type, payload.group_id, payload.call_id
    if signal_type not in CALL_SIGNAL_TYPES:
        raise HTTPException(status_code=422, detail="Unknown call signal.")
    await require_group_member(username, group_id)
    target = payload.to
    if target and (target == username or not await is_group_member(group_id, target)):
        raise HTTPException(status_code=403, detail="Call recipient is not a member of this chat.")

    event = payload.model_dump(exclude_none=True, exclude={"timed_out"})
    event.update({"from": username, "username": username})
    ref = call_reference(group_id, call_id)
    transitions = {"call_invite", "call_accept", "call_reject", "call_hangup"}
    group = await get_group(group_id, username) if signal_type in transitions else None
    if signal_type in transitions and not group:
        raise HTTPException(status_code=404, detail="This chat has ended.")
    is_direct = bool(group and group["is_direct"])

    if signal_type == "call_invite":
        media = payload.media or "video"
        if media == "video" and not await video_calls_enabled():
            raise HTTPException(status_code=403, detail="Video calls are disabled.")
        if media == "audio" and sdp_has_video(payload.sdp or ""):
            raise HTTPException(status_code=422, detail="Voice calls cannot include video.")
        event["media"] = media
        targets = {target} if target else set(await list_group_usernames(group_id)) - {username}
        if len(targets) > int(os.getenv("MAX_GROUP_USERS", "1000")):
            raise HTTPException(status_code=409, detail="This chat has too many members for a group call.")
        started = await begin_call(group_id, call_id, username, event, targets)
        if started == "busy":
            return {"ok": True, "busy": True}
        if started != "started":
            raise HTTPException(status_code=409, detail="This call already exists.")
        if not is_direct:
            await set_group_live_call(group_id, event, ttl=180)
        await publish_call_log(event, is_direct=is_direct, timed_out=False)
        await publish_message(event)
        return {"ok": True}

    call = await get_call_session(group_id, call_id, username, *([target] if target else []))
    if not call:
        raise HTTPException(status_code=404, detail="This call has ended.")
    host, media = call["host"], call["media"]
    joined = f"joined:{username}" in call
    invited = f"invited:{username}" in call
    event["media"] = media

    if signal_type == "call_accept":
        if target != host or username == host or (is_direct and not invited):
            raise HTTPException(status_code=403, detail="You cannot accept this call.")
    elif signal_type in {"call_reject", "call_hangup"}:
        if not (joined or invited) or (target and not (f"joined:{target}" in call or f"invited:{target}" in call)):
            raise HTTPException(status_code=403, detail="You cannot change this call.")
        if payload.scope == "all" and (username != host or target):
            raise HTTPException(status_code=403, detail="Only the host can end a group call.")
        if signal_type == "call_reject" and target != host:
            raise HTTPException(status_code=403, detail="A decline must be sent to the host.")
        if signal_type == "call_hangup" and not is_direct and target:
            raise HTTPException(status_code=403, detail="Group call leave signals cannot target another member.")
    elif not joined or not target or f"joined:{target}" not in call:
        raise HTTPException(status_code=403, detail="Call signaling requires two active participants.")

    if signal_type not in {"call_reject", "call_hangup", "call_ice"}:
        if media == "video" and not await video_calls_enabled():
            raise HTTPException(status_code=403, detail="Video calls are disabled.")
        if media == "audio" and sdp_has_video(payload.sdp or ""):
            raise HTTPException(status_code=422, detail="Voice calls cannot include video.")

    if signal_type == "call_accept":
        if not await set_call_busy(username, ref, ttl=120):
            raise HTTPException(status_code=409, detail="You are already in another call.")
        if not await update_call_participant(group_id, call_id, username, joined=True):
            await clear_call_busy_if(username, ref)
            raise HTTPException(status_code=404, detail="This call has ended.")
        await clear_call_ring(username, group_id, call_id)
        await set_call_busy(host, ref, ttl=120)
        if not is_direct:
            await set_group_live_call(group_id, {"call_id": call_id, "from": host, "media": media}, ttl=180)
    elif signal_type in {"call_reject", "call_hangup"}:
        end_for_all = is_direct or (signal_type == "call_hangup" and payload.scope == "all")
        if end_for_all:
            names = await end_call(group_id, call_id)
            await clear_group_live_call(group_id, call_id)
        else:
            await update_call_participant(group_id, call_id, username, joined=False)
            names = {username}
        for name in names:
            await clear_call_ring(name, group_id, call_id)
            await clear_call_busy_if(name, ref)

    await publish_message(event)
    if signal_type in transitions:
        await publish_call_log(event, is_direct=is_direct, timed_out=payload.timed_out)
    return {"ok": True}


@api_v1.get("/webrtc/inbox")
async def webrtc_inbox(username: str = Depends(get_current_user)):
    invite = await get_call_ring(username)
    if invite:
        group_id = parse_group_id(invite.get("group_id"))
        call_id = invite.get("call_id")
        if not group_id or not isinstance(call_id, str) or not await is_group_member(group_id, username):
            return {"invite": None}
        call = await get_call_session(group_id, call_id, username)
        if f"invited:{username}" not in call or (call["media"] != "audio" and not await video_calls_enabled()):
            return {"invite": None}
    return {"invite": invite}


@api_v1.get("/webrtc/live")
async def webrtc_live(username: str = Depends(get_current_user)):
    allow_video = await video_calls_enabled()
    groups = await list_groups(username)
    calls = []
    for group in groups:
        if not group.get("is_member") or group.get("is_direct"):
            continue
        live = await get_group_live_call(int(group["id"]))
        if not live or (not allow_video and live.get("media") != "audio"):
            continue
        live["name"] = group.get("name")
        calls.append(live)
    return {"calls": calls, "video_calls_enabled": allow_video}


@api_v1.post("/webrtc/sfu/{call_id}")
async def webrtc_sfu_offer(
    payload: webrtc_sfu.SfuOfferRequest, request: Request,
    call_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,80}$"),
    username: str = Depends(get_current_user),
):
    await rate_limiter.check(request, "sfu-offer", 24, 60, subject=username)
    call = await require_call_participant(payload.group_id, call_id, username)
    if webrtc_mode() != "sfu":
        raise HTTPException(status_code=409, detail="SFU mode is not enabled.")
    if call["media"] == "video" and not await video_calls_enabled():
        raise HTTPException(status_code=403, detail="Video calls are disabled.")
    if call["media"] == "audio" and sdp_has_video(payload.sdp):
        raise HTTPException(status_code=422, detail="Voice calls cannot include video.")
    try:
        answer = await webrtc_sfu.join_offer(call_id, username, payload.group_id, payload.sdp, call["media"])
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"sdp": answer, "type": "answer"}


@api_v1.post("/webrtc/sfu/{call_id}/answer")
async def webrtc_sfu_answer(
    payload: webrtc_sfu.SfuAnswerRequest, request: Request,
    call_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,80}$"),
    group_id: int = Query(gt=0, le=2147483647),
    username: str = Depends(get_current_user),
):
    await rate_limiter.check(request, "sfu-answer", 30, 60, subject=username)
    call = await require_call_participant(group_id, call_id, username)
    if call["media"] == "video" and not await video_calls_enabled():
        raise HTTPException(status_code=403, detail="Video calls are disabled.")
    if call["media"] == "audio" and sdp_has_video(payload.sdp):
        raise HTTPException(status_code=422, detail="Voice calls cannot include video.")
    try:
        await webrtc_sfu.apply_answer(call_id, username, group_id, payload.sdp)
    except KeyError:
        raise HTTPException(status_code=404, detail="No SFU session for this call.")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"ok": True}


@api_v1.post("/webrtc/sfu/{call_id}/leave")
async def webrtc_sfu_leave(
    call_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,80}$"),
    group_id: int = Query(gt=0, le=2147483647),
    username: str = Depends(get_current_user),
):
    await require_group_member(username, group_id)
    await webrtc_sfu.leave(call_id, username, group_id)
    return {"ok": True}


@api_v1.get("/me")
async def me(username: str = Depends(get_current_user)):
    user = await get_user_by_username(username)
    became_online = await heartbeat_app(username)
    if became_online:
        await publish_message({"type": "presence", "username": username, "online": True})
    asyncio.create_task(_ack_in_app(username))
    return {
        "username": username,
        "is_admin": bool(user and user.get("is_admin")),
        "email": (user or {}).get("email") or "",
    }


async def update_me_email(body: EmailUpdateRequest, username: str) -> dict:
    try:
        user = await update_user_email(username, body.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "username": user["username"],
        "is_admin": bool(user.get("is_admin")),
        "email": user.get("email") or "",
    }


@api_v1.patch("/me")
async def update_me(body: EmailUpdateRequest, username: str = Depends(get_current_user)):
    return await update_me_email(body, username)


@api_v1.post("/me")
async def update_me_post(body: EmailUpdateRequest, username: str = Depends(get_current_user)):
    return await update_me_email(body, username)


async def _ack_in_app(username: str) -> None:
    try:
        rows = await mark_delivered_for_recipient(username)
        grouped: dict[int, list[int]] = {}
        for message_id, group_id in rows:
            grouped.setdefault(group_id, []).append(message_id)
        for group_id, ids in grouped.items():
            await publish_message({"type": "delivered", "ids": ids, "group_id": group_id})
    except Exception:
        return


@api_v1.get("/groups")
async def groups(username: str = Depends(get_current_user)):
    return await list_groups(username)


@api_v1.post("/groups/{group_id}/call-activity")
async def group_call_activity(
    group_id: int,
    call_id: str = Query(min_length=1, max_length=80),
    username: str = Depends(get_current_user),
):
    call = await require_call_participant(group_id, call_id, username)
    ref = call_reference(group_id, call_id)
    if await get_call_busy(username) != ref or not await update_call_participant(group_id, call_id, username, joined=True):
        raise HTTPException(status_code=409, detail="This call is no longer active.")
    if not await touch_chat(group_id):
        raise HTTPException(status_code=404, detail="This chat has expired.")
    await set_call_busy(username, ref, ttl=120)
    live = await get_group_live_call(group_id)
    if live and live.get("call_id") == call_id:
        await set_group_live_call(group_id, {"call_id": call_id, "from": call["host"], "media": call["media"]})
    return {"ok": True}


@api_v1.post("/encryption/devices")
async def encryption_device(payload: EncryptionDeviceRequest, username: str = Depends(get_current_user)):
    if not await register_encryption_device(username, payload.device_id, payload.encryption_key, payload.signing_key):
        raise HTTPException(status_code=409, detail="This device ID already has different encryption keys.")
    return {"ok": True}


@api_v1.get("/groups/{group_id}/encryption-devices")
async def group_encryption_devices(group_id: int, username: str = Depends(get_current_user)):
    await require_group_member(username, group_id)
    return await list_encryption_devices(group_id)


@api_v1.post("/groups")
async def groups_create(payload: CreateGroupRequest, username: str = Depends(get_current_user)):
    name = payload.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Group name must be at least 2 characters")
    group = await create_group(name, username)
    await add_group_member_cache(group["id"], username)
    return group


@api_v1.get("/groups/{group_id}")
async def groups_get(group_id: int, username: str = Depends(get_current_user)):
    group = await get_group(group_id, username)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    if not group["is_member"]:
        raise HTTPException(status_code=403, detail="You are not a member of this group")
    await add_group_member_cache(group_id, username)
    return await apply_peer_presence(group)


@api_v1.post("/groups/{group_id}/join")
async def groups_join(group_id: int, username: str = Depends(get_current_user)):
    group = await get_group(group_id, username)
    if not group or (group["is_default"] and not group["is_member"]):
        raise HTTPException(status_code=404, detail="Group not found")
    if group.get("is_direct"):
        raise HTTPException(status_code=400, detail="This is a private conversation")
    added = await add_group_member(group_id, username)
    await add_group_member_cache(group_id, username)
    group = await get_group(group_id, username)
    return {"joined": added or True, **group}


@api_v1.get("/people")
async def people(username: str = Depends(get_current_user)):
    return await apply_presence(await list_people(username))


@api_v1.get("/direct")
async def direct_chats(username: str = Depends(get_current_user)):
    return await apply_presence(await list_direct_chats(username), key="peer")


@api_v1.get("/inbox")
async def inbox(username: str = Depends(get_current_user)):
    return await unread_inbox(username)


@api_v1.post("/groups/{group_id}/read")
async def groups_read(group_id: int, username: str = Depends(get_current_user)):
    await require_group_member(username, group_id)
    await mark_group_read(group_id, username)
    return await unread_inbox(username)


@api_v1.post("/direct")
async def direct_open(payload: DirectChatRequest, username: str = Depends(get_current_user)):
    try:
        group = await get_or_create_direct_chat(username, payload.username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await add_group_member_cache(group["id"], username)
    peer = group.get("peer") or payload.username.strip()
    await add_group_member_cache(group["id"], peer)
    return group


@api_v1.post("/strangers/search")
async def find_stranger(
    payload: StrangerSearchRequest, request: Request, username: str = Depends(get_current_user)
):
    guest_id = request.state.guest_id
    if guest_id is None:
        raise HTTPException(status_code=403, detail="Continue as a guest to chat with a stranger.")
    country_code = None
    if payload.start:
        await record_guest_activity(username, guest_id)
        # Use the client address resolved by Uvicorn's trusted proxy configuration.
        address = request.client.host if request.client else None
        country_code = lookup_country(
            getattr(request.app.state, "country_database", None),
            address,
            cloudflare_country=request.headers.get("CF-IPCountry"),
            cloudflare_visitor=request.headers.get("CF-Connecting-IP"),
        )
    match = await search_stranger(
        guest_id, username, payload.search_id, payload.start, payload.previous_group_id, country_code=country_code
    )
    if match["status"] == "unavailable":
        raise HTTPException(status_code=409, detail="Your encryption device is not ready. Try again.")
    left_chat = match.get("left_chat")
    if left_chat:
        try:
            await publish_message({"type": "stranger_left", **left_chat})
        except Exception:
            logging.getLogger(__name__).exception("Could not publish stranger departure for room %s", left_chat["group_id"])
    if match["status"] == "matched":
        await add_group_member_cache(match["group_id"], username)
    return match


@api_v1.delete("/strangers/search/{search_id}")
async def stop_stranger_search(search_id: UUID, request: Request, _username: str = Depends(get_current_user)):
    guest_id = request.state.guest_id
    if guest_id is None:
        raise HTTPException(status_code=403, detail="This search requires a guest session.")
    await cancel_stranger_search(guest_id, search_id)
    return {"ok": True}


@api_v1.post("/strangers/{group_id}/feedback")
async def submit_chat_feedback(
    payload: ChatFeedbackRequest,
    group_id: int = Path(gt=0, le=2147483647),
    identity: tuple[str, int] = Depends(get_guest_identity),
):
    # The signed guest identity can rate its finished chat for the lifetime of the feedback slot.
    if not await save_chat_feedback(group_id, payload.feedback_round, identity[1], payload.positive):
        raise HTTPException(status_code=404, detail="Feedback is unavailable for this chat.")
    return {"ok": True}


@api_v1.post("/strangers/{group_id}/feedback-text")
async def submit_chat_feedback_text(
    payload: ChatFeedbackTextRequest,
    group_id: int = Path(gt=0, le=2147483647),
    identity: tuple[str, int] = Depends(get_guest_identity),
):
    feedback_text = payload.feedback_text.strip()
    if not feedback_text:
        raise HTTPException(status_code=422, detail="Feedback text cannot be empty.")
    if not await save_chat_feedback_comment(group_id, payload.feedback_round, identity[1], feedback_text):
        raise HTTPException(status_code=404, detail="Feedback is unavailable for this chat.")
    return {"ok": True}


@api_v1.get("/messages")
async def messages(
    username: str = Depends(get_current_user),
    group_id: int = Query(ge=1),
):
    await require_group_member(username, group_id)
    return await get_recent_messages(group_id=group_id)


@api_v1.get("/messages/{message_id}")
async def get_message(message_id: int, username: str = Depends(get_current_user)):
    message = await get_message_by_id(message_id)
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")
    if message["group_id"] is None or not await is_group_member(message["group_id"], username):
        raise HTTPException(status_code=404, detail="Message not found")
    return message


@api_v1.patch("/messages/{message_id}")
async def edit_message(
    message_id: int,
    payload: UpdateMessageRequest,
    username: str = Depends(get_current_user),
):
    try:
        updated = await update_message(message_id, username, payload.message)
    except ForeignKeyViolation:
        raise HTTPException(status_code=404, detail="This chat has expired.") from None
    if not updated:
        raise HTTPException(status_code=404, detail="Message not found or not yours")

    if updated["group_id"] is not None:
        await publish_message({"type": "update", **updated})
    return updated


@api_v1.delete("/messages/{message_id}")
async def remove_message(message_id: int, username: str = Depends(get_current_user)):
    deleted = await delete_message(message_id, username)
    if not deleted:
        raise HTTPException(status_code=404, detail="Message not found or not yours")

    if deleted["group_id"] is not None:
        await publish_message({"type": "delete", "id": deleted["id"], "group_id": deleted["group_id"]})
    return {"id": deleted["id"]}


@api_v1.get("/online")
async def online(
    group_id: int = Query(ge=1),
    username: str = Depends(get_current_user),
):
    await require_group_member(username, group_id)
    max_users = int(os.getenv("MAX_GROUP_USERS", "1000"))
    users = await get_online_users(group_id)
    return {"users": users, "count": len(users), "max_users": max_users}


@api_v1.get("/online-count")
async def online_count():
    try:
        return {"count": await count_active_users()}
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Online count unavailable.") from exc


@api_v1.get("/health")
async def health():
    return {"ok": db_startup_error is None, "database": "offline" if db_startup_error else "online"}


@api_v1.get("/status")
async def status():
    return await health()


@api_v1.get("/admin/status")
async def admin_status(_admin: dict = Depends(get_current_admin)):
    return {
        "message": database_offline_detail() if db_startup_error else "api server running",
        "postgres": await postgres_status(),
        "redis": await redis_status(),
        "message_writer_queue": message_writer.queue_depth,
        "messaging": "erlang/otp (WebSockets are not served by FastAPI)",
    }


@api_v1.get("/admin/session", response_model=AdminSessionResponse)
async def admin_session(admin: dict = Depends(get_current_admin)):
    return {"username": admin["username"], "csrf_token": admin["csrf_token"]}


@api_v1.post("/admin/logout")
async def admin_logout(request: Request, response: Response, _admin: dict = Depends(get_current_admin)):
    await delete_admin_session(request.state.admin_session)
    clear_admin_cookie(response)
    return {"ok": True}


@api_v1.get("/admin/overview")
async def admin_overview(admin: dict = Depends(get_current_admin)):
    stats = await community_stats()
    online = await get_global_online_users()
    max_users = int(os.getenv("MAX_GROUP_USERS", "1000"))
    return {
        **stats,
        "can_change_password": admin["guest_last_active"] is None,
        "chat_feedback": await chat_feedback_totals(),
        "video_calls_enabled": await video_calls_enabled(),
        "online": {"users": online, "count": len(online), "max_users": max_users},
        "postgres": await postgres_status(),
        "redis": await redis_status(),
        "message_writer_queue": message_writer.queue_depth,
    }


@api_v1.get("/admin/chat-feedback")
async def admin_chat_feedback(_admin: dict = Depends(get_current_admin)):
    return await list_chat_feedback_comments()


@api_v1.patch("/admin/video-calls")
async def admin_video_calls(payload: VideoCallsSettingsRequest, _admin: dict = Depends(get_current_admin)):
    await set_video_calls_enabled(payload.enabled)
    if not payload.enabled:
        try:
            await webrtc_sfu.close_video_calls()
        except Exception:
            logging.getLogger(__name__).exception("Could not immediately close video calls")
    return {"video_calls_enabled": payload.enabled}


@api_v1.patch("/admin/password")
async def change_admin_password(
    payload: AdminPasswordRequest, request: Request, response: Response, admin: dict = Depends(get_current_admin)
):
    if admin["guest_last_active"] is not None:
        raise HTTPException(status_code=403, detail="Password changes are available for password-based admin accounts.")
    await rate_limiter.check(request, "admin-password", 5, 60)

    current = payload.current_password.get_secret_value()
    new = payload.new_password.get_secret_value()
    if len(new) < 15 or not new.strip() or len(new.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400,
            detail="Use at least 15 characters, including a non-whitespace character, and at most 72 UTF-8 bytes.",
        )

    old_hash = admin["password_hash"]
    if (
        not current
        or len(current.encode("utf-8")) > 72
        or not await asyncio.to_thread(verify_password, current, old_hash)
    ):
        raise HTTPException(status_code=400, detail="The current password is incorrect.")
    if new == current:
        raise HTTPException(status_code=400, detail="Choose a different password.")

    new_hash = await asyncio.to_thread(hash_password, new)
    if not await update_admin_password(admin["id"], old_hash, new_hash):
        raise HTTPException(status_code=409, detail="The account changed. Try again with the current password.")
    clear_admin_cookie(response)
    return {"ok": True}


@api_v1.get("/admin/members")
async def admin_members(_admin: dict = Depends(get_current_admin)):
    return await list_members()


@api_v1.patch("/admin/members/{username}")
async def admin_set_role(
    username: str,
    payload: AdminRoleRequest,
    admin: dict = Depends(get_current_admin),
):
    try:
        updated = await set_member_admin(username, payload.is_admin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Member not found")
    return updated


@api_v1.delete("/admin/members/{username}")
async def admin_remove_member(username: str, admin: dict = Depends(get_current_admin)):
    if username == admin["username"]:
        raise HTTPException(status_code=400, detail="You cannot remove your own account")
    try:
        deleted = await delete_member(username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Member not found")
    await invalidate_username_cache(username)
    return {"username": username}


@api_v1.get("/admin/messages")
async def admin_messages(_admin: dict = Depends(get_current_admin)):
    messages = await get_recent_messages(limit=100)
    for message in messages:
        if message["message"].startswith(ENCRYPTED_MESSAGE_PREFIX):
            message["message"] = "Encrypted message"
    return messages


@api_v1.get("/admin/chats")
async def admin_active_chats(
    before_id: int | None = Query(default=None, gt=0, le=2147483647),
    _admin: dict = Depends(get_current_admin),
):
    chats = await list_active_chats(51, before_id)
    return {"chats": chats[:50], "next_before_id": chats[49]["id"] if len(chats) > 50 else None}


@api_v1.get("/admin/chats/{group_id}")
async def admin_chat_activity(
    group_id: int = Path(gt=0, le=2147483647),
    before_id: int | None = Query(default=None, gt=0, le=9223372036854775807),
    _admin: dict = Depends(get_current_admin),
):
    activity = await get_active_chat_activity(group_id, 51, before_id)
    if not activity:
        raise HTTPException(status_code=404, detail="This chat has ended.")
    messages = activity["messages"]
    return {
        "chat": activity["chat"],
        "messages": messages[:50],
        "next_before_id": messages[49]["id"] if len(messages) > 50 else None,
    }


@api_v1.delete("/admin/chats/{group_id}")
async def admin_end_chat(group_id: int = Path(gt=0, le=2147483647), admin: dict = Depends(get_current_admin)):
    if not await end_direct_chat(group_id):
        raise HTTPException(status_code=404, detail="This direct chat is no longer active.")
    logging.getLogger(__name__).info("Admin %s ended direct chat %s", admin["username"], group_id)
    try:
        await release_expired_chats(clear_expired_chat, group_id)
    except Exception:
        logging.getLogger(__name__).exception("Could not immediately clear room %s", group_id)
    return {"id": group_id}


@api_v1.delete("/admin/messages/{message_id}")
async def admin_remove_message(message_id: int, _admin: dict = Depends(get_current_admin)):
    deleted = await delete_message_by_id(message_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Message not found")
    if deleted["group_id"] is not None:
        await publish_message({"type": "delete", "id": deleted["id"], "group_id": deleted["group_id"]})
    return {"id": deleted["id"]}


app.include_router(api_v1)
