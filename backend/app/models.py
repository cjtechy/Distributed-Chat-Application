from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr

ENCRYPTED_MESSAGE_PREFIX = "e2ee:"
ENCRYPTED_MESSAGE_PATTERN = r"^e2ee:(v1:[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{23,21355}|v2:[A-Za-z0-9_-]+)$"
ENCRYPTED_MESSAGE_MAX_LENGTH = 1_000_000
TermsVersion = Literal["v2"]


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1)
    captcha_id: UUID
    captcha_answer: str = Field(min_length=1, max_length=16)


class AdminPasswordRequest(BaseModel):
    current_password: SecretStr
    new_password: SecretStr


class AdminSessionResponse(BaseModel):
    username: str
    csrf_token: str


class VideoCallsSettingsRequest(BaseModel):
    enabled: bool = Field(strict=True)


class CallSignalRequest(BaseModel):
    type: str = Field(max_length=24)
    group_id: int = Field(gt=0, le=2147483647)
    call_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    to: str | None = Field(default=None, min_length=1, max_length=32)
    media: Literal["audio", "video"] | None = None
    scope: Literal["all", "leave"] | None = None
    sdp: str | None = Field(default=None, max_length=200_000)
    candidate: dict[str, Any] | None = None
    timed_out: bool = False


class GuestSessionRequest(BaseModel):
    username: str | None = Field(default=None, pattern=r"^guest_[0-9a-f]{24}$", min_length=30, max_length=30)
    secret: str = Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)
    accepted_terms_version: TermsVersion
    captcha_id: UUID
    captcha_answer: str = Field(min_length=1, max_length=16)


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    is_admin: bool = False


class ChatMessage(BaseModel):
    message: str = Field(max_length=ENCRYPTED_MESSAGE_MAX_LENGTH, pattern=ENCRYPTED_MESSAGE_PATTERN)


class UpdateMessageRequest(ChatMessage):
    pass


class EncryptionDeviceRequest(BaseModel):
    device_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", max_length=36)
    encryption_key: str = Field(pattern=r"^[A-Za-z0-9_-]+$", min_length=100, max_length=900)
    signing_key: str = Field(pattern=r"^[A-Za-z0-9_-]+$", min_length=100, max_length=300)


class AdminRoleRequest(BaseModel):
    is_admin: bool


class EmailUpdateRequest(BaseModel):
    email: str = Field(default="", max_length=120)


class CreateGroupRequest(BaseModel):
    name: str = Field(min_length=2, max_length=40)


class DirectChatRequest(BaseModel):
    username: str = Field(min_length=1, max_length=32)


class StrangerSearchRequest(BaseModel):
    search_id: UUID
    start: bool = False
    previous_group_id: int | None = Field(default=None, gt=0)


class ChatFeedbackRequest(BaseModel):
    feedback_round: int = Field(ge=0, le=2147483647)
    positive: bool = Field(strict=True)


class ChatFeedbackTextRequest(BaseModel):
    feedback_round: int = Field(ge=0, le=2147483647)
    feedback_text: str = Field(min_length=1, max_length=1000)
