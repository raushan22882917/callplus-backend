import re
import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from app.services.dialer import DIALER_MODES
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_E164 = re.compile(r"^\+[1-9]\d{6,14}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _e164(value: str) -> str:
    value = value.strip()
    if not _E164.match(value):
        raise ValueError("must be E.164, e.g. +919876543210")
    return value


def _hhmm(value: str) -> str:
    if not _HHMM.match(value):
        raise ValueError("must be HH:MM (24h)")
    return value


class _Read(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- DND ---------------------------------------------------------------------------


class DndCreate(BaseModel):
    e164_number: str
    note: str | None = Field(default=None, max_length=255)

    _number = field_validator("e164_number")(_e164)


class DndRead(_Read):
    id: uuid.UUID
    e164_number: str
    source: str
    note: str | None
    created_at: datetime


class DndCheckRequest(BaseModel):
    e164_number: str
    timezone: str | None = None
    enforce_quiet_hours: bool = True

    _number = field_validator("e164_number")(_e164)


class DndCheckResponse(BaseModel):
    allowed: bool
    reason: str | None


# --- dialer ---------------------------------------------------------------------------


class DialerSettingsBase(BaseModel):
    mode: Literal["preview", "progressive", "power", "predictive"] = "progressive"
    pacing_ratio: float = Field(default=1.5, ge=1.0, le=10.0)
    max_concurrent: int = Field(default=5, ge=1, le=200)
    abandon_rate_cap: float = Field(default=0.03, ge=0.0, le=0.5)
    default_timezone: str = "Asia/Kolkata"
    call_window_start: str = "09:00"
    call_window_end: str = "21:00"
    quiet_hours_start: str = "21:00"
    quiet_hours_end: str = "09:00"
    daily_call_limit: int | None = Field(default=None, ge=1)
    per_customer_daily_cap: int | None = Field(default=None, ge=1, le=50)
    per_customer_weekly_cap: int | None = Field(default=None, ge=1, le=200)
    max_attempts: int = Field(default=3, ge=1, le=20)
    retry_schedule_minutes: list[int] = Field(default_factory=lambda: [60, 240, 1440], max_length=20)
    route_qualified_to_user_id: uuid.UUID | None = None

    _times = field_validator(
        "call_window_start", "call_window_end", "quiet_hours_start", "quiet_hours_end"
    )(_hhmm)

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        assert v in DIALER_MODES
        return v

    @field_validator("default_timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("unknown IANA timezone") from exc
        return v

    @field_validator("retry_schedule_minutes")
    @classmethod
    def _retry(cls, v: list[int]) -> list[int]:
        if any(m < 1 or m > 60 * 24 * 14 for m in v):
            raise ValueError("retry delays must be between 1 minute and 14 days")
        return v


class DialerSettingsWrite(DialerSettingsBase):
    pass


class DialerSettingsRead(_Read, DialerSettingsBase):
    id: uuid.UUID
    campaign_id: uuid.UUID


class DispositionCreate(BaseModel):
    disposition: Literal[
        "answered",
        "interested",
        "qualified",
        "not_interested",
        "callback",
        "wrong_number",
        "dnc",
        "no_answer",
        "busy",
        "failed",
        "voicemail",
        "abandoned",
    ]
    notes: str | None = Field(default=None, max_length=2000)
    callback_at: datetime | None = None
    qualified: bool = False
    call_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _check_callback(self) -> "DispositionCreate":
        if self.disposition == "callback" and self.callback_at is None:
            raise ValueError("callback disposition requires callback_at")
        return self


class OutcomeRead(_Read):
    id: uuid.UUID
    contact_id: uuid.UUID
    call_id: uuid.UUID | None
    disposition: str
    source: str
    qualified: bool
    notes: str | None
    callback_at: datetime | None
    created_at: datetime


class PreviewContact(BaseModel):
    contact_id: uuid.UUID
    customer_id: uuid.UUID
    name: str
    phone: str | None
    timezone: str
    attempts: int
