"""Requests for a phone number from the platform's own Exotel account.

See app/services/platform_numbers.py.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

NumberRequestStatus = Literal["pending", "assigned", "declined", "cancelled"]


class NumberRequestCreate(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class NumberRequestRead(BaseModel):
    id: uuid.UUID
    status: NumberRequestStatus
    note: str | None
    admin_note: str | None
    phone_number: str | None  # the assigned number, e.g. +918000000002
    created_at: datetime
    resolved_at: datetime | None


class AdminNumberRequestRow(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_name: str
    tenant_slug: str
    plan_tier: str | None
    requested_by_email: str | None
    note: str | None
    status: NumberRequestStatus
    admin_note: str | None
    phone_number: str | None
    created_at: datetime
    resolved_at: datetime | None


class AdminAssignNumber(BaseModel):
    e164: str = Field(min_length=8, max_length=20)
    ai_agent_id: uuid.UUID | None = None


class AdminDeclineRequest(BaseModel):
    admin_note: str | None = Field(default=None, max_length=500)


class PlatformExotelNumber(BaseModel):
    e164: str
    assigned: bool
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    phone_number_id: uuid.UUID | None


class PlatformExotelStatus(BaseModel):
    configured: bool
    missing: list[str]
    stream_url: str | None
    setup_steps: list[str]
    numbers: list[PlatformExotelNumber]
    error: str | None
