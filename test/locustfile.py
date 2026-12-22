"""
Load test the REST API with Locust.

Run from the repo root (Erlang must be running on WS_HOST, default ws://127.0.0.1:8080):
  pip install -r test/requirements.txt
  LOAD_GROUP_ID=<test-group-id> locust -f test/locustfile.py --host=http://127.0.0.1:8000
"""

import json
import os
import threading
import time

import requests
from encrypted_payload import encrypted_payload
from guest_session import guest_payload, room_ticket
from locust import HttpUser, LoadTestShape, User, between, events, task
from websocket import WebSocketConnectionClosedException, create_connection

LOAD_WS_ONLY = os.getenv("LOAD_WS_ONLY", "").lower() in ("1", "true", "yes")
LOAD_GROUP_ID = int(os.getenv("LOAD_GROUP_ID", "0"))
if LOAD_GROUP_ID < 1:
    raise ValueError("Set LOAD_GROUP_ID to the ID of a user-created test group.")

_user_id_lock = threading.Lock()
_next_user_id = 0
_token_pool: list[tuple[str, str]] | None = None


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


class AdaptiveLoadShape(LoadTestShape):
    """
    Ramps concurrent users while latency and error rate stay within limits.
    Holds when the API degrades, then retries the ramp after a recovery window.
    """

    min_users = _env_int("LOAD_START_USERS", 10)
    max_users = _env_int("LOAD_MAX_USERS", 100_000)
    spawn_rate = _env_int("LOAD_SPAWN_RATE", 5)
    max_p95_ms = _env_float("LOAD_MAX_P95_MS", 500)
    max_fail_ratio = _env_float("LOAD_MAX_FAIL_RATIO", 0.02)
    min_requests = _env_int("LOAD_MIN_REQUESTS", 50)
    recovery_ticks = _env_int("LOAD_RECOVERY_TICKS", 15)
    max_runtime = _env_int("LOAD_MAX_RUNTIME_SEC", 3600)
    step_users = _env_int("LOAD_STEP_USERS", 0)

    _target_users = 0
    _holding = False
    _hold_ticks_left = 0
    _last_log_second = -1

    def _step_size(self) -> int:
        return self.step_users if self.step_users > 0 else self.spawn_rate

    def _metrics(self):
        stats = self.runner.stats
        total_requests = 0
        total_failures = 0
        p95_values: list[float] = []

        for entry in stats.entries.values():
            if entry.name in ("/v1/guest", "/v1/login"):
                continue
            total_requests += entry.num_requests
            total_failures += entry.num_failures
            if entry.num_requests:
                p95_values.append(entry.get_response_time_percentile(0.95) or 0.0)

        if total_requests == 0:
            return 0.0, 0.0, 0

        p95 = max(p95_values) if p95_values else 0.0
        fail_ratio = total_failures / total_requests
        return p95, fail_ratio, total_requests

    def _spawn_rate(self, holding: bool) -> float:
        # Locust crashes on spawn_rate=0 (ZeroDivisionError). Use 1 when holding steady.
        return 1 if holding else self.spawn_rate

    def _log(self, message: str):
        run_time = int(self.get_run_time())
        if run_time != self._last_log_second:
            self._last_log_second = run_time
            print(message, flush=True)

    def tick(self):
        run_time = self.get_run_time()
        if run_time > self.max_runtime:
            self._log(f"[adaptive] Max runtime {self.max_runtime}s reached - stopping.")
            return None

        if self._target_users < self.min_users:
            self._target_users = self.min_users

        current = self.runner.user_count
        p95, fail_ratio, chat_requests = self._metrics()

        if chat_requests >= self.min_requests:
            healthy = p95 <= self.max_p95_ms and fail_ratio <= self.max_fail_ratio

            if not healthy:
                if not self._holding:
                    self._log(
                        f"[adaptive] Slowdown — p95={p95:.0f}ms failures={fail_ratio:.1%}. "
                        f"Holding at ~{current} users for {self.recovery_ticks}s."
                    )
                self._holding = True
                self._hold_ticks_left = self.recovery_ticks
                self._target_users = max(current, self.min_users)
                return self._target_users, self._spawn_rate(holding=True)

            if self._holding:
                if self._hold_ticks_left > 0:
                    self._hold_ticks_left -= 1
                    return self._target_users, self._spawn_rate(holding=True)
                self._holding = False
                self._log(
                    f"[adaptive] Recovered — p95={p95:.0f}ms failures={fail_ratio:.1%}. Ramping again."
                )

        if self._target_users >= self.max_users:
            if int(run_time) % 10 == 0:
                self._log(
                    f"[adaptive] At max users ({self.max_users}). "
                    f"current={current} p95={p95:.0f}ms failures={fail_ratio:.1%}"
                )
            return self._target_users, self._spawn_rate(holding=True)

        if not self._holding:
            step = self._step_size()
            self._target_users = min(self._target_users + step, self.max_users)
            if int(run_time) % 5 == 0:
                self._log(
                    f"[adaptive] target={self._target_users} current={current} "
                    f"spawn_rate={self.spawn_rate}/s p95={p95:.0f}ms failures={fail_ratio:.1%}"
                )

        rate = self._spawn_rate(holding=self._holding)
        return self._target_users, rate


def _guest_timeout() -> int:
    return _env_int("LOAD_GUEST_TIMEOUT", 30)


def _ws_connect_timeout() -> int:
    return _env_int("LOAD_WS_CONNECT_TIMEOUT", 30)


def _auth_mode() -> str:
    mode = os.getenv("LOAD_AUTH_MODE", "").lower()
    if mode:
        return mode
    if os.getenv("LOAD_TOKEN_FILE"):
        return "token"
    return "guest"


def _load_token_pool() -> list[tuple[str, str]]:
    global _token_pool
    if _token_pool is not None:
        return _token_pool

    token_file = os.getenv("LOAD_TOKEN_FILE")
    if not token_file:
        raise RuntimeError("LOAD_TOKEN_FILE is required for token auth mode")

    with open(token_file, encoding="utf-8") as handle:
        data = json.load(handle)

    users = data.get("users", [])
    if not users:
        raise RuntimeError(f"No users found in token file: {token_file}")

    _token_pool = [(entry["username"], entry["token"]) for entry in users]
    return _token_pool


def _next_pool_credentials() -> tuple[str, str]:
    global _next_user_id
    pool = _load_token_pool()
    with _user_id_lock:
        uid = _next_user_id % len(pool)
        _next_user_id += 1
    return pool[uid]


def _http_auth(client) -> tuple[str | None, str | None]:
    if _auth_mode() == "token":
        return _next_pool_credentials()
    with client.post(
        "/v1/guest",
        json=guest_payload(),
        catch_response=True,
        timeout=_guest_timeout(),
    ) as response:
        if response.status_code != 200:
            response.failure(f"Guest sign-in failed: {response.status_code}")
            return None, None

        data = response.json()
        response.success()
        return data["username"], data["access_token"]


def _ws_credentials(host: str) -> tuple[str, str]:
    if _auth_mode() == "token":
        return _next_pool_credentials()

    response = requests.post(
        f"{host}/v1/guest",
        json=guest_payload(),
        timeout=_guest_timeout(),
    )
    response.raise_for_status()
    data = response.json()
    return data["username"], data["access_token"]


class ChatHttpUser(HttpUser):
    """Simulates users hitting REST endpoints."""

    weight = 0 if LOAD_WS_ONLY else _env_int("LOAD_HTTP_WEIGHT", 1)
    wait_time = between(1, 3)
    token: str | None = None
    auth_headers: dict[str, str] = {}

    def on_start(self):
        _, token = _http_auth(self.client)
        if not token:
            return

        self.auth_headers = {"Authorization": f"Bearer {token}"}
        response = self.client.post(
            f"/v1/groups/{LOAD_GROUP_ID}/join",
            headers=self.auth_headers,
            name="/v1/groups/:id/join",
        )
        response.raise_for_status()
        self.token = token

    @task(5)
    def get_messages(self):
        if not self.token:
            return
        self.client.get("/v1/messages", params={"group_id": LOAD_GROUP_ID}, headers=self.auth_headers, name="/v1/messages")

    @task(2)
    def get_online(self):
        if not self.token:
            return
        self.client.get("/v1/online", params={"group_id": LOAD_GROUP_ID}, headers=self.auth_headers, name="/v1/online")

    @task(2)
    def get_status(self):
        if not self.token:
            return
        self.client.get("/v1/status", headers=self.auth_headers, name="/v1/status")

    @task(1)
    def get_me(self):
        if not self.token:
            return
        self.client.get("/v1/me", headers=self.auth_headers, name="/v1/me")

    @task(1)
    def guest_activity(self):
        if self.token:
            self.client.post("/v1/guest/activity", headers=self.auth_headers)


class ChatWebSocketUser(User):
    """Simulates users connected over WebSocket sending chat messages."""

    weight = _env_int("LOAD_WS_WEIGHT", 1)
    wait_time = between(3, 8)

    def on_start(self):
        start = time.time()
        try:
            self.username, self.token = _ws_credentials(self.environment.host)
            requests.post(
                f"{self.environment.host}/v1/groups/{LOAD_GROUP_ID}/join",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=_guest_timeout(),
            ).raise_for_status()
            ticket = room_ticket(self.environment.host, self.token, LOAD_GROUP_ID, _ws_connect_timeout())
            ws_host = os.getenv("WS_HOST", "ws://127.0.0.1:8080").rstrip("/")
            self.ws_url = f"{ws_host}/v1/ws?group={LOAD_GROUP_ID}"

            self.ws = create_connection(self.ws_url, timeout=_ws_connect_timeout())
            self.ws.send(json.dumps({"type": "auth", "ticket": ticket}))
            self.ws.recv()
            events.request.fire(
                request_type="WS",
                name="/v1/ws connect",
                response_time=(time.time() - start) * 1000,
                response_length=0,
                exception=None,
            )
        except Exception as exc:
            events.request.fire(
                request_type="WS",
                name="/v1/ws connect",
                response_time=(time.time() - start) * 1000,
                response_length=0,
                exception=exc,
            )
            raise

    def on_stop(self):
        if hasattr(self, "ws"):
            try:
                self.ws.close()
            except Exception:
                pass

    @task(1)
    def guest_activity(self):
        requests.post(
            f"{self.environment.host}/v1/guest/activity",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=_guest_timeout(),
        ).raise_for_status()

    @task(4)
    def send_message(self):
        start = time.time()
        payload = json.dumps({"message": encrypted_payload()})
        try:
            self.ws.send(payload)
            self.ws.recv()
            events.request.fire(
                request_type="WS",
                name="/v1/ws send",
                response_time=(time.time() - start) * 1000,
                response_length=len(payload),
                exception=None,
            )
        except WebSocketConnectionClosedException as exc:
            events.request.fire(
                request_type="WS",
                name="/v1/ws send",
                response_time=(time.time() - start) * 1000,
                response_length=0,
                exception=exc,
            )
            raise
        except Exception as exc:
            events.request.fire(
                request_type="WS",
                name="/v1/ws send",
                response_time=(time.time() - start) * 1000,
                response_length=0,
                exception=exc,
            )

    @task(1)
    def send_typing(self):
        start = time.time()
        payload = json.dumps({"type": "typing"})
        try:
            self.ws.send(payload)
            events.request.fire(
                request_type="WS",
                name="/v1/ws typing",
                response_time=(time.time() - start) * 1000,
                response_length=len(payload),
                exception=None,
            )
        except Exception as exc:
            events.request.fire(
                request_type="WS",
                name="/v1/ws typing",
                response_time=(time.time() - start) * 1000,
                response_length=0,
                exception=exc,
            )
