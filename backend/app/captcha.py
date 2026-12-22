import asyncio
import base64
import secrets
from hmac import compare_digest
from uuid import UUID, uuid4

from captcha.image import ImageCaptcha
from fastapi import HTTPException
from redis.exceptions import RedisError

from app.redis import redis_client

CAPTCHA_PREFIX = "chat:captcha:"
CAPTCHA_TTL_SECONDS = 180
CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def render_image(answer: str) -> str:
    with ImageCaptcha(width=260, height=80).generate(answer) as image:
        return base64.b64encode(image.read()).decode("ascii")


async def create_captcha() -> dict:
    challenge_id = uuid4()
    answer = "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(6))
    image = await asyncio.to_thread(render_image, answer)
    try:
        await redis_client.set(f"{CAPTCHA_PREFIX}{challenge_id}", answer, ex=CAPTCHA_TTL_SECONDS)
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="CAPTCHA is temporarily unavailable.") from exc
    return {"id": str(challenge_id), "image": image}


async def require_captcha(challenge_id: UUID, answer: str) -> None:
    try:
        expected = await redis_client.getdel(f"{CAPTCHA_PREFIX}{challenge_id}")
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="CAPTCHA is temporarily unavailable.") from exc
    normalized = answer.strip().upper()
    if expected is None or not normalized.isascii() or not compare_digest(expected, normalized):
        raise HTTPException(status_code=400, detail="That CAPTCHA was incorrect or expired. Try the new image.")
