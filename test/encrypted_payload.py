from secrets import token_urlsafe


def encrypted_payload() -> str:
    """Create an opaque test payload for measuring ciphertext transport."""
    return f"e2ee:v1:{token_urlsafe(32)}.{token_urlsafe(12)}.{token_urlsafe(64)}"
