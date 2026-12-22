import os
from secrets import token_hex
from uuid import uuid4

import requests
from redis import Redis


def guest_payload() -> dict[str, str]:
    redis_url = os.environ.get("LOAD_CAPTCHA_REDIS_URL")
    if not redis_url:
        raise RuntimeError("Set LOAD_CAPTCHA_REDIS_URL to the isolated test deployment's Redis URL.")
    challenge = uuid4()
    answer = token_hex(3).upper()
    with Redis.from_url(redis_url) as redis:
        redis.set(f"chat:captcha:{challenge}", answer, ex=180)
    return {
        "secret": token_hex(32),
        "accepted_terms_version": "v2",
        "captcha_id": str(challenge),
        "captcha_answer": answer,
    }


def room_ticket(host: str, token: str, group_id: int, timeout: int) -> str:
    response = requests.get(
        f"{host}/v1/ws-ticket",
        params={"group_id": group_id},
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()["ticket"]
