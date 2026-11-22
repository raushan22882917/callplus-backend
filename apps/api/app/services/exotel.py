"""Exotel, the Indian phone carrier every workspace takes and makes calls through.

A workspace saves its own Exotel API key and token. We give it a
private stream address to put in its Exotel flow; when a call arrives, Exotel streams the audio
to our realtime gateway, which asks `accept_call` below who owns it. The address's secret is what
ties a call to a workspace; it is stored only as a hash, so it can be shown once and replaced.

Outbound calls use the same flow: Exotel rings the customer from the workspace's ExoPhone and, when
they answer, runs the flow (App ID saved as `outbound_app_id`), whose Voicebot step streams the call
to the gateway like an incoming one.

The platform can also have its own Exotel account (EXOTEL_PLATFORM_* settings). A super admin
assigns its ExoPhones to workspaces (PhoneNumber.platform_owned). Those calls stream to the
platform's stream address, are tied to a workspace by the dialled number, and go out on the
platform's credentials.
"""

import hashlib
import hmac
import json
import re
import secrets
import uuid
from urllib.parse import urlparse

import httpx
from app.core.config import get_settings
from app.core.crypto import decrypt_secret
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    Call,
    Integration,
    IntegrationCredential,
    IntegrationStatus,
    PhoneNumber,
)

PROVIDER = "exotel"
# Exotel runs two regions; an account belongs to one of them (shown in its API settings).
SUBDOMAINS = ("api.exotel.com", "api.in.exotel.com")


class ExotelError(Exception):
    """Something the person connecting Exotel can fix, in plain words."""


def to_e164(raw: str, default_country: str = "91") -> str:
    """Exotel sends numbers as 09876543210, 9876543210 or +919876543210; we store +919876543210."""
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


def to_exotel_local(e164: str) -> str:
    """+912241491386 -> 02241491386: how Exotel lists an Indian ExoPhone, and the CallerId
    it expects."""
    if e164.startswith("+91") and len(e164) == 13:
        return "0" + e164[3:]
    return e164


def is_recording_url(url: str | None) -> bool:
    """Whether a stored recording link points at Exotel (the only carrier we fetch recordings from)."""
    host = (urlparse(url or "").hostname or "").lower()
    return host == "exotel.com" or host.endswith((".exotel.com", ".exotel.in"))


def new_stream_key() -> str:
    return secrets.token_urlsafe(32)


def hash_stream_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def stream_url(key: str) -> str:
    """The address the workspace pastes into its Exotel Voicebot step."""
    base = get_settings().realtime_ws_url
    base = base[: -len("/ws/twilio")] if base.endswith("/ws/twilio") else base.rstrip("/")
    return f"{base}/ws/exotel?k={key}"


# ------------------------------------------------------------------ the platform's own account

PLATFORM_SETTINGS = (
    ("EXOTEL_PLATFORM_SUBDOMAIN", "exotel_platform_subdomain"),
    ("EXOTEL_PLATFORM_ACCOUNT_SID", "exotel_platform_account_sid"),
    ("EXOTEL_PLATFORM_API_KEY", "exotel_platform_api_key"),
    ("EXOTEL_PLATFORM_API_TOKEN", "exotel_platform_api_token"),
    ("EXOTEL_PLATFORM_APP_ID", "exotel_platform_app_id"),
    ("EXOTEL_PLATFORM_STREAM_KEY", "exotel_platform_stream_key"),
)
PLATFORM_NOT_CONFIGURED = (
    "This number is provided by CallPlus, but the platform's Exotel account is not set up yet. "
    "Please contact support."
)


def platform_missing() -> list[str]:
    """Names of the EXOTEL_PLATFORM_* settings that are empty (or a subdomain we do not allow)."""
    settings = get_settings()
    missing = [
        name for name, attr in PLATFORM_SETTINGS if not str(getattr(settings, attr) or "").strip()
    ]
    subdomain = (settings.exotel_platform_subdomain or "").strip()
    if subdomain and subdomain not in SUBDOMAINS and "EXOTEL_PLATFORM_SUBDOMAIN" not in missing:
        missing.insert(0, "EXOTEL_PLATFORM_SUBDOMAIN")
    return missing


def platform_configured() -> bool:
    return not platform_missing()


def platform_credentials() -> dict | None:
    """The platform account's details in the same shape as get_credentials, or None until all six
    settings are filled in."""
    if not platform_configured():
        return None
    s = get_settings()
    return {
        "api_key": s.exotel_platform_api_key.strip(),
        "api_token": s.exotel_platform_api_token.strip(),
        "account_sid": s.exotel_platform_account_sid.strip(),
        "subdomain": s.exotel_platform_subdomain.strip(),
        "outbound_app_id": s.exotel_platform_app_id.strip(),
    }


def platform_stream_url() -> str | None:
    key = (get_settings().exotel_platform_stream_key or "").strip()
    return stream_url(key) if key else None


def is_platform_stream_key(key: str) -> bool:
    """Constant-time check of a stream key against EXOTEL_PLATFORM_STREAM_KEY."""
    expected = (get_settings().exotel_platform_stream_key or "").strip()
    if not expected or not key:
        return False
    return hmac.compare_digest(expected.encode(), key.encode())


async def check_credentials(
    *, subdomain: str, account_sid: str, api_key: str, api_token: str
) -> None:
    """Asks Exotel for the account balance: cheap, and fails with 401 when the details are wrong."""
    if subdomain not in SUBDOMAINS:
        raise ExotelError(
            "Pick the region shown in your Exotel API settings (Singapore or Mumbai)."
        )
    url = f"https://{subdomain}/v1/Accounts/{account_sid}/Balance.json"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, auth=(api_key, api_token))
    except httpx.HTTPError as exc:
        raise ExotelError("We couldn't reach Exotel. Please try again in a moment.") from exc
    if response.status_code in (401, 403):
        raise ExotelError(
            "Exotel did not accept this API key and token. "
            "Copy them again from Exotel → API Settings."
        )
    if response.status_code in (400, 404):
        # Exotel answers 400 for an Account SID it has never heard of, or one in the other region.
        raise ExotelError("Exotel does not recognise this Account SID. Check the SID and the region.")
    if response.status_code >= 400:
        raise ExotelError(
            f"Exotel answered with an error ({response.status_code}). Please check the details."
        )


async def connect(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    subdomain: str,
    account_sid: str,
    api_key: str,
    api_token: str,
) -> tuple[Integration, str]:
    """Saves the workspace's Exotel details and returns (integration, new stream key).

    Connecting again replaces the details and the stream key, so an old address stops working.
    """
    key = new_stream_key()
    config = {
        "account_sid": account_sid,
        "subdomain": subdomain,
        "stream_key_sha256": hash_stream_key(key),
    }
    previous = await _integration(db, tenant_id)
    if previous is not None and previous.config.get("outbound_app_id"):
        config["outbound_app_id"] = previous.config["outbound_app_id"]
    secret = json.dumps({"api_key": api_key, "api_token": api_token})

    from app.api.v1.integrations import _upsert_integration  # same upsert the other providers use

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
        raise ExotelError("Connect your Exotel account first.")
    key = new_stream_key()
    integration.config = {**integration.config, "stream_key_sha256": hash_stream_key(key)}
    return key


async def get_credentials(db: AsyncSession, tenant_id: uuid.UUID) -> dict | None:
    """This workspace's Exotel API key and token (for outbound calls), or None if not connected."""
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
        "account_sid": integration.config["account_sid"],
        "subdomain": integration.config["subdomain"],
        "outbound_app_id": integration.config.get("outbound_app_id"),
    }


async def list_incoming_numbers(db: AsyncSession, tenant_id: uuid.UUID) -> list[dict[str, str]]:
    """The ExoPhones already on this workspace's Exotel account, as +91 numbers.

    Exotel sells the number after its own KYC. This only reads the numbers that account already has,
    so they can be added here without copying them out of the Exotel dashboard.
    """
    creds = await get_credentials(db, tenant_id)
    if creds is None:
        raise ExotelError("Connect your Exotel account first.")
    return await fetch_incoming_numbers(creds)


async def list_platform_numbers() -> list[dict[str, str]]:
    """The ExoPhones on the platform's own Exotel account."""
    creds = platform_credentials()
    if creds is None:
        raise ExotelError("The platform's Exotel account is not configured.")
    return await fetch_incoming_numbers(
        creds, reconnect_hint="Check the EXOTEL_PLATFORM_* settings."
    )


async def fetch_incoming_numbers(
    creds: dict, *, reconnect_hint: str = "Connect Exotel again."
) -> list[dict[str, str]]:
    url = (
        f"https://{creds['subdomain']}/v1/Accounts/{creds['account_sid']}/IncomingPhoneNumbers.json"
    )
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(url, auth=(creds["api_key"], creds["api_token"]))
    except httpx.HTTPError as exc:
        raise ExotelError("We couldn't reach Exotel. Please try again in a moment.") from exc
    if response.status_code in (401, 403):
        raise ExotelError(f"Exotel did not accept the saved API key. {reconnect_hint}")
    if response.status_code >= 400:
        raise ExotelError(f"Exotel could not list numbers ({response.status_code}).")
    try:
        body = response.json()
    except ValueError as exc:
        raise ExotelError("Exotel answered with something we could not read.") from exc
    raw = (body.get("IncomingPhoneNumbers") or body).get("PhoneNumber") or []
    if isinstance(raw, dict):
        raw = [raw]
    numbers: list[dict[str, str]] = []
    for item in raw:
        phone = str(item.get("PhoneNumber") or item.get("phone_number") or "").strip()
        if not phone:
            continue
        numbers.append({
            "e164": to_e164(phone),
            "name": str(item.get("FriendlyName") or item.get("friendly_name") or phone),
        })
    return numbers


async def tenant_for_stream_key(db: AsyncSession, stream_key: str) -> uuid.UUID | None:
    """Which workspace does this stream address belong to? None if it is unknown or switched off."""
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
    """The platform-owned Exotel number with this e164, in whichever workspace it is assigned to.
    Read across workspaces like tenant_for_stream_key (no tenant scope is set on these requests)."""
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


# ------------------------------------------------------------------ outbound calls


async def set_outbound_app_id(db: AsyncSession, tenant_id: uuid.UUID, app_id: str) -> Integration:
    """Which Exotel flow (App ID, e.g. 1367464) runs when an outbound call is answered."""
    integration = await _integration(db, tenant_id)
    if integration is None:
        raise ExotelError("Connect your Exotel account first.")
    app_id = app_id.strip()
    if not app_id.isdigit():
        raise ExotelError(
            "The App ID is the number next to your flow in Exotel's App Bazaar, e.g. 1367464."
        )
    integration.config = {**integration.config, "outbound_app_id": app_id}
    return integration


async def is_exotel_number(db: AsyncSession, tenant_id: uuid.UUID, e164: str | None) -> bool:
    """Whether this is one of the workspace's own Exotel numbers."""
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


async def exotel_number(
    db: AsyncSession, tenant_id: uuid.UUID, e164: str | None
) -> PhoneNumber | None:
    """The workspace's Exotel number row (its own or one the platform assigned), or None."""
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
    """Whether any of these is a platform-owned number assigned to this workspace."""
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


async def credentials_for_call(db: AsyncSession, call: Call) -> dict | None:
    """The Exotel account a call ran on: the platform's for a platform-owned number (either end),
    otherwise the workspace's own. None when that account is not available."""
    if await is_platform_number(db, call.tenant_id, call.from_number, call.to_number):
        return platform_credentials()
    return await get_credentials(db, call.tenant_id)


async def prefer_indian_cli(
    db: AsyncSession, tenant_id: uuid.UUID, to_number: str | None, from_number: str | None
) -> str | None:
    """An Indian mobile hears fewer spam warnings when the caller ID is an Indian
    Exotel number. Used only when this workspace already has one."""
    if not (to_number or "").startswith("+91") or not from_number:
        return from_number
    if await is_exotel_number(db, tenant_id, from_number):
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
    """Key for Exotel callback URLs. Never the login key outside local development."""
    settings = get_settings()
    secret = (settings.exotel_webhook_secret or "").strip()
    if not secret and settings.is_local:
        secret = settings.jwt_secret_key
    if not secret:
        return None
    return secret.encode()


def _status_token(call_id: uuid.UUID) -> str:
    # Exotel does not sign its callbacks, so the URL carries proof that we issued it for this call.
    key = _status_key()
    if key is None:
        return ""
    return hmac.new(key, f"exotel-status:{call_id}".encode(), hashlib.sha256).hexdigest()[:32]


def status_token_ok(call_id: uuid.UUID, token: str) -> bool:
    expected = _status_token(call_id)
    if not expected or not token:
        return False
    return hmac.compare_digest(expected, token)


def status_callback_url(call_id: uuid.UUID) -> str:
    base = get_settings().public_base_url
    return (
        f"{base}/api/v1/webhooks/telephony/exotel/status"
        f"?call_id={call_id}&t={_status_token(call_id)}"
    )


def _exotel_error_message(response: httpx.Response) -> str:
    try:
        message = response.json().get("RestException", {}).get("Message") or ""
    except ValueError:
        message = ""
    if response.status_code in (401, 403) and not message:
        return (
            "Exotel did not accept the saved API key and token. "
            "Connect Exotel again under Integrations."
        )
    if message:
        return f"Exotel refused the call: {message}"
    return f"Exotel refused the call ({response.status_code}). Please try again."


async def _post(url: str, data: dict, *, auth: tuple[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=15) as client:
        return await client.post(url, data=data, auth=auth)


async def place_outbound_call(db: AsyncSession, call: Call) -> str:
    """Has Exotel ring call.to_number from the ExoPhone call.from_number; returns Exotel's CallSid.

    When the customer answers, Exotel runs the workspace's flow, whose Voicebot step streams the
    call to the gateway; /internal/exotel/start then finds this call by its CallSid."""
    number = await exotel_number(db, call.tenant_id, call.from_number)
    if number is None:
        raise ExotelError(
            "Calls go out through Exotel. Add the ExoPhone you bought in Exotel under Phone "
            "Numbers and call from it."
        )
    if number.platform_owned:
        # A number CallPlus provides: it lives on the platform's Exotel account and flow.
        creds = platform_credentials()
        if creds is None:
            raise ExotelError(PLATFORM_NOT_CONFIGURED)
        app_id = creds["outbound_app_id"]
    else:
        creds = await get_credentials(db, call.tenant_id)
        if creds is None:
            raise ExotelError(
                "Connect your Exotel account under Integrations to call from this number."
            )
        app_id = creds.get("outbound_app_id")
        if not app_id:
            raise ExotelError(
                "To call out from an Exotel number, add your Exotel flow's App ID under "
                "Integrations → Exotel (App Bazaar lists it next to the flow)."
            )
    account_sid = creds["account_sid"]
    url = f"https://{creds['subdomain']}/v1/Accounts/{account_sid}/Calls/connect.json"
    data = {
        "From": call.to_number,  # the customer: Exotel rings this leg first
        "CallerId": to_exotel_local(call.from_number or ""),
        "Url": f"http://my.exotel.com/{account_sid}/exoml/start_voice/{app_id}",
        "CallType": "trans",
        "StatusCallback": status_callback_url(call.id),
        "StatusCallbackEvents[0]": "terminal",
        "StatusCallbackContentType": "application/json",
        "CustomField": str(call.id),
    }
    try:
        response = await _post(url, data, auth=(creds["api_key"], creds["api_token"]))
    except httpx.HTTPError as exc:
        raise ExotelError("We couldn't reach Exotel. Please try again in a moment.") from exc
    if response.status_code >= 400:
        raise ExotelError(_exotel_error_message(response))
    try:
        return response.json()["Call"]["Sid"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ExotelError("Exotel accepted the call but did not say which call it was.") from exc

