import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
import jwt
from dotenv import load_dotenv

from app.security import SECRET_KEY

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "24"))
BCRYPT_ROUNDS = int(os.getenv("BCRYPT_ROUNDS", "12"))
GUEST_USERNAME = re.compile(r"guest_[0-9a-f]{24}", re.ASCII)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode()


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def is_guest_username(username: str) -> bool:
    return GUEST_USERNAME.fullmatch(username) is not None


def create_access_token(username: str, guest_id: int | None = None, *, is_admin: bool = False) -> str:
    expires = datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS)
    payload = {"sub": username, "exp": expires}
    if guest_id is not None:
        payload["guest_id"] = guest_id
    elif is_admin:
        payload["admin"] = True
    return jwt.encode(payload, SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> tuple[str, int | None] | None:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username = payload.get("sub")
        guest_id = payload.get("guest_id")
        if not isinstance(username, str):
            return None
        if is_guest_username(username) and (type(guest_id) is not int or guest_id <= 0):
            return None
        return username, guest_id
    except jwt.PyJWTError:
        return None
