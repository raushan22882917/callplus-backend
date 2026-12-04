"""Vobiz, the Indian phone carrier every workspace takes and makes calls through
(https://www.vobiz.ai/docs/introduction).

A workspace saves its Vobiz Auth ID and Auth Token. We give it a private Answer URL
(webhook) and/or WebSocket stream address; when a call arrives or is answered, Vobiz
streams audio to our realtime gateway (`/ws/vobiz`), which asks `/internal/vobiz/start`
who owns it.

Outbound calls use `POST /api/v1/Account/{auth_id}/Call/` with `answer_url` pointing
to `/api/v1/webhooks/telephony/vobiz/answer`, which returns VobizXML `<Stream>` pointing
to `/ws/vobiz`.
"""

import hashlib
import hmac
import json
import re
import secrets
import uuid
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

import httpx
from app.core.config import get_settings
from app.core.crypto import decrypt_secret
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    Call,
    CallStatus,
    Integration,
    IntegrationCredential,
    IntegrationStatus,
    PhoneNumber,
)

PROVIDER = "vobiz"


class VobizError(Exception):
    """Something the person connecting Vobiz can fix, in plain words."""


def to_e164(raw: str, default_country: str = "91") -> str:
    """Normalise 09876543210, 9876543210 or +919876543210 to +919876543210."""
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return ""
    if text.startswith("+"):
        return "+" + digits
    if digits.startswith("00"):
        return "+" + digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        return "+" + default_country + digits[1:]
    if len(digits) == 10:
        return "+" + default_country + digits
    return "+" + digits


def new_stream_key() -> str:
    return secrets.token_urlsafe(32)


def hash_stream_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def stream_url(key: str, *, from_number: str | None = None, to_number: str | None = None) -> str:
    """The WebSocket address Vobiz streams call audio to."""
    base = get_settings().realtime_ws_url
    base = base[: -len("/ws/twilio")] if base.endswith("/ws/twilio") else base.rstrip("/")
    params: dict[str, str] = {"k": key}
    if from_number:
        params["from"] = from_number
    if to_number:
        params["to"] = to_number
    return f"{base}/ws/vobiz?{urlencode(params)}"


def answer_xml(ws_url: str) -> str:
    """VobizXML instructing Vobiz to open a bidirectional mu-law 8kHz audio stream."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        '<Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">'
        f"{xml_escape(ws_url)}"
        "</Stream>"
        "</Response>"
    )


def _api_base() -> str:
    return (get_settings().vobiz_api_base_url or "https://api.vobiz.ai").rstrip("/")


def _auth_headers(auth_id: str, auth_token: str) -> dict[str, str]:
    return {
        "X-Auth-ID": auth_id,
        "X-Auth-Token": auth_token,
        "Content-Type": "application/json",
    }


# ------------------------------------------------------------------ the platform's own account

PLATFORM_SETTINGS = (
    ("VOBIZ_PLATFORM_AUTH_ID", "vobiz_platform_auth_id"),
    ("VOBIZ_PLATFORM_AUTH_TOKEN", "vobiz_platform_auth_token"),
    ("VOBIZ_PLATFORM_STREAM_KEY", "vobiz_platform_stream_key"),
)
PLATFORM_NOT_CONFIGURED = (
    "This number is provided by CallPlus, but the platform's Vobiz account is not set up yet. "
    "Please contact support."
)


def platform_missing() -> list[str]:
    settings = get_settings()
    return [
        name for name, attr in PLATFORM_SETTINGS if not str(getattr(settings, attr) or "").strip()
    ]


def platform_configured() -> bool:
    return not platform_missing()


def platform_credentials() -> dict | None:
    if not platform_configured():
        return None
    s = get_settings()
    return {
        "auth_id": s.vobiz_platform_auth_id.strip(),
        "auth_token": s.vobiz_platform_auth_token.strip(),
        "stream_key": s.vobiz_platform_stream_key.strip(),
    }


def platform_stream_url() -> str | None:
    key = (get_settings().vobiz_platform_stream_key or "").strip()
    return stream_url(key) if key else None


def platform_answer_url() -> str | None:
    """The Answer URL for the platform's Vobiz Application. It carries the platform stream
    key, so only a request through this exact address is streamed to the gateway."""
    key = (get_settings().vobiz_platform_stream_key or "").strip()
    if not key:
        return None
    base = get_settings().public_base_url
    return f"{base}/api/v1/webhooks/telephony/vobiz/answer?{urlencode({'k': key})}"


def is_platform_stream_key(key: str) -> bool:
    expected = (get_settings().vobiz_platform_stream_key or "").strip()
    if not expected or not key:
        return False
    return hmac.compare_digest(expected.encode(), key.encode())


async def check_credentials(*, auth_id: str, auth_token: str) -> None:
    """Checks Vobiz credentials by listing owned numbers (per_page=1)."""
    url = f"{_api_base()}/api/v1/Account/{auth_id}/numbers"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                url, params={"per_page": 1}, headers=_auth_headers(auth_id, auth_token)
            )
    except httpx.HTTPError as exc:
        raise VobizError("We couldn't reach Vobiz. Please try again in a moment.") from exc
    if response.status_code in (401, 403):
        raise VobizError(
            "Vobiz did not accept this Auth ID and Auth Token. "
            "Copy them again from console.vobiz.ai → API Settings."
        )
    if response.status_code == 404:
        raise VobizError("Vobiz does not recognise this Auth ID.")
    if response.status_code >= 400:
        raise VobizError(
            f"Vobiz answered with an error ({response.status_code}). Please check the details."
        )


async def connect(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    auth_id: str,
    auth_token: str,
) -> tuple[Integration, str]:
    """Saves the workspace's Vobiz details and returns (integration, new stream key)."""
    key = new_stream_key()
    config = {
        "auth_id": auth_id,
        "stream_key_sha256": hash_stream_key(key),
    }
    secret = json.dumps({"auth_id": auth_id, "auth_token": auth_token})

    from app.api.v1.integrations import _upsert_integration

    integration = await _upsert_integration(
        db, tenant_id=tenant_id, provider=PROVIDER, config=config, secret=secret
    )
    return integration, key


async def _integration(db: AsyncSession, tenant_id: uuid.UUID) -> Integration | None:
    result = await db.execute(
        select(Integration).where(
            Integration.tenant_id == tenant_id, Integration.provider == PROVIDER
        )
    )
    return result.scalar_one_or_none()


async def regenerate_stream_key(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    integration = await _integration(db, tenant_id)
    if integration is None:
        raise VobizError("Connect your Vobiz account first.")
    key = new_stream_key()
    integration.config = {**integration.config, "stream_key_sha256": hash_stream_key(key)}
    return key


async def get_credentials(db: AsyncSession, tenant_id: uuid.UUID) -> dict | None:
    result = await db.execute(
        select(Integration, IntegrationCredential)
        .join(IntegrationCredential, IntegrationCredential.integration_id == Integration.id)
        .where(
            Integration.tenant_id == tenant_id,
            Integration.provider == PROVIDER,
            Integration.status == IntegrationStatus.CONNECTED,
        )
    )
    row = result.first()
    if row is None:
        return None
    integration, credential = row
    data = json.loads(decrypt_secret(credential.encrypted_secret))
    return {
        **data,
        "auth_id": integration.config.get("auth_id") or data.get("auth_id"),
    }


async def list_incoming_numbers(db: AsyncSession, tenant_id: uuid.UUID) -> list[dict[str, str]]:
    creds = await get_credentials(db, tenant_id)
    if creds is None:
        raise VobizError("Connect your Vobiz account first.")
    return await fetch_incoming_numbers(creds)


async def list_platform_numbers() -> list[dict[str, str]]:
    creds = platform_credentials()
    if creds is None:
        raise VobizError("The platform's Vobiz account is not configured.")
    return await fetch_incoming_numbers(
        creds, reconnect_hint="Check the VOBIZ_PLATFORM_* settings."
    )


async def fetch_incoming_numbers(
    creds: dict, *, reconnect_hint: str = "Connect Vobiz again."
) -> list[dict[str, str]]:
    auth_id = creds["auth_id"]
    url = f"{_api_base()}/api/v1/Account/{auth_id}/numbers"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                url,
                params={"per_page": 100},
                headers=_auth_headers(auth_id, creds["auth_token"]),
            )
    except httpx.HTTPError as exc:
        raise VobizError("We couldn't reach Vobiz. Please try again in a moment.") from exc
    if response.status_code in (401, 403):
        raise VobizError(f"Vobiz did not accept the saved credentials. {reconnect_hint}")
    if response.status_code >= 400:
        raise VobizError(f"Vobiz could not list numbers ({response.status_code}).")
    try:
        body = response.json()
    except ValueError as exc:
        raise VobizError("Vobiz answered with something we could not read.") from exc
    raw = body.get("objects") or body.get("numbers") or body.get("data") or []
    if isinstance(raw, dict):
        raw = [raw]
    numbers: list[dict[str, str]] = []
    for item in raw:
        phone = str(
            item.get("number")
            or item.get("phone_number")
            or item.get("did")
            or item.get("e164")
            or ""
        ).strip()
        if not phone:
            continue
        numbers.append({
            "e164": to_e164(phone),
            "name": str(item.get("alias") or item.get("friendly_name") or phone),
        })
    return numbers


async def tenant_for_stream_key(db: AsyncSession, stream_key: str) -> uuid.UUID | None:
    wanted = hash_stream_key(stream_key)
    result = await db.execute(
        select(Integration).where(
            Integration.provider == PROVIDER,
            Integration.status == IntegrationStatus.CONNECTED,
            Integration.config["stream_key_sha256"].as_string() == wanted,
        )
    )
    integration = result.scalar_one_or_none()
    return integration.tenant_id if integration else None


async def platform_number(db: AsyncSession, e164: str | None) -> PhoneNumber | None:
    if not e164:
        return None
    result = await db.execute(
        select(PhoneNumber).where(
            PhoneNumber.e164_number == e164,
            PhoneNumber.platform_owned.is_(True),
            PhoneNumber.provider == PROVIDER,
        )
    )
    return result.scalar_one_or_none()


async def is_vobiz_number(db: AsyncSession, tenant_id: uuid.UUID, e164: str | None) -> bool:
    if not e164:
        return False
    result = await db.execute(
        select(PhoneNumber.id).where(
            PhoneNumber.tenant_id == tenant_id,
            PhoneNumber.e164_number == e164,
            PhoneNumber.provider == PROVIDER,
        )
    )
    return result.first() is not None


async def vobiz_number(
    db: AsyncSession, tenant_id: uuid.UUID, e164: str | None
) -> PhoneNumber | None:
    if not e164:
        return None
    result = await db.execute(
        select(PhoneNumber).where(
            PhoneNumber.tenant_id == tenant_id,
            PhoneNumber.e164_number == e164,
            PhoneNumber.provider == PROVIDER,
        )
    )
    return result.scalar_one_or_none()


async def is_platform_number(db: AsyncSession, tenant_id: uuid.UUID, *numbers: str | None) -> bool:
    wanted = [n for n in numbers if n]
    if not wanted:
        return False
    result = await db.execute(
        select(PhoneNumber.id).where(
            PhoneNumber.tenant_id == tenant_id,
            PhoneNumber.e164_number.in_(wanted),
            PhoneNumber.provider == PROVIDER,
            PhoneNumber.platform_owned.is_(True),
        )
    )
    return result.first() is not None


async def prefer_indian_cli(
    db: AsyncSession, tenant_id: uuid.UUID, to_number: str | None, from_number: str | None
) -> str | None:
    if not (to_number or "").startswith("+91") or not from_number:
        return from_number
    if await is_vobiz_number(db, tenant_id, from_number):
        return from_number
    alt = (
        await db.execute(
            select(PhoneNumber.e164_number)
            .where(PhoneNumber.tenant_id == tenant_id, PhoneNumber.provider == PROVIDER)
            .limit(1)
        )
    ).scalar_one_or_none()
    return alt or from_number


def _status_key() -> bytes | None:
    settings = get_settings()
    secret = (settings.vobiz_webhook_secret or "").strip()
    if not secret and settings.is_local:
        secret = settings.jwt_secret_key
    if not secret:
        return None
    return secret.encode()


def _status_token(call_id: uuid.UUID) -> str:
    key = _status_key()
    if key is None:
        return ""
    return hmac.new(key, f"vobiz-status:{call_id}".encode(), hashlib.sha256).hexdigest()[:32]


def status_token_ok(call_id: uuid.UUID, token: str) -> bool:
    expected = _status_token(call_id)
    if not expected or not token:
        return False
    return hmac.compare_digest(expected, token)


def status_callback_url(call_id: uuid.UUID) -> str:
    base = get_settings().public_base_url
    return (
        f"{base}/api/v1/webhooks/telephony/vobiz/status"
        f"?call_id={call_id}&t={_status_token(call_id)}"
    )


def answer_callback_url(call_id: uuid.UUID) -> str:
    base = get_settings().public_base_url
    return (
        f"{base}/api/v1/webhooks/telephony/vobiz/answer"
        f"?call_id={call_id}&t={_status_token(call_id)}"
    )


def _vobiz_error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
        message = str(body.get("error") or body.get("message") or "")
    except ValueError:
        message = ""
    if response.status_code in (401, 403) and not message:
        return (
            "Vobiz did not accept the saved Auth ID and Auth Token. "
            "Connect Vobiz again under Integrations."
        )
    if message:
        return f"Vobiz refused the call: {message}"
    return f"Vobiz refused the call ({response.status_code}). Please try again."


def is_demo_number(*numbers: str | None) -> bool:
    """Whether a call uses the shared demo number, so its demo caps (1 call, short length)
    apply. Always False while DEMO_TEST_LIMITS_ENABLED is off."""
    settings = get_settings()
    demo = (settings.demo_test_number or "").strip()
    if not demo or not settings.demo_test_limits_enabled:
        return False
    return any((n or "").strip() == demo for n in numbers)


async def ensure_demo_call_allowed(
    db: AsyncSession, tenant_id: uuid.UUID, *numbers: str | None, exclude_call_id: uuid.UUID | None = None
) -> None:
    """Allows at most 1 test call per workspace on the shared demo number."""
    if not is_demo_number(*numbers):
        return
    demo = get_settings().demo_test_number.strip()
    q = select(func.count(Call.id)).where(
        Call.tenant_id == tenant_id,
        (Call.from_number == demo) | (Call.to_number == demo),
        Call.status.in_([CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS, CallStatus.COMPLETED]),
    )
    if exclude_call_id is not None:
        q = q.where(Call.id != exclude_call_id)
    used = (await db.execute(q)).scalar_one() or 0
    if used >= 1:
        raise VobizError(
            "You have already used your 1 free demo test call (max 1 minute). "
            "Request your own number under Phone Numbers or connect your own Vobiz account under Integrations."
        )


async def place_outbound_call(db: AsyncSession, call: Call) -> str:
    """Places an outbound call via Vobiz REST API; returns Vobiz's request/call UUID."""
    await ensure_demo_call_allowed(
        db, call.tenant_id, call.from_number, call.to_number, exclude_call_id=call.id
    )
    number = await vobiz_number(db, call.tenant_id, call.from_number)
    if number is None:
        raise VobizError(
            "Calls go out through Vobiz. Add your Vobiz number under Phone Numbers and call from it."
        )
    if number.platform_owned:
        creds = platform_credentials()
        if creds is None:
            raise VobizError(PLATFORM_NOT_CONFIGURED)
    else:
        creds = await get_credentials(db, call.tenant_id)
        if creds is None:
            raise VobizError(
                "Connect your Vobiz account under Integrations to call from this number."
            )

    auth_id = creds["auth_id"]
    url = f"{_api_base()}/api/v1/Account/{auth_id}/Call/"
    payload = {
        "from": call.from_number,
        "to": call.to_number,
        "answer_url": answer_callback_url(call.id),
        "answer_method": "POST",
        "hangup_url": status_callback_url(call.id),
        "hangup_method": "POST",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url, json=payload, headers=_auth_headers(auth_id, creds["auth_token"])
            )
    except httpx.HTTPError as exc:
        raise VobizError("We couldn't reach Vobiz. Please try again in a moment.") from exc
    if response.status_code >= 400:
        raise VobizError(_vobiz_error_message(response))
    try:
        body = response.json()
        return str(body.get("request_uuid") or body.get("call_uuid") or body["api_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise VobizError("Vobiz accepted the call but did not return a call UUID.") from exc
