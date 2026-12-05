"""SMS through Vobiz (https://www.vobiz.ai/docs/sms/api/messages/send-message.md).

Sending: POST {api}/api/v1/Account/{auth_id}/Sms/Message/ with the X-Auth-ID /
X-Auth-Token headers, JSON {"from", "to": [..], "text"} and, for India, the DLT
ids (dltEntityId, dltHeaderId, dltTemplateId). The workspace's own Vobiz account
is used when it connected one; a workspace on a number CallPlus provides uses
CallPlus's platform account instead. Either way it is metered like every other SMS.

Settings live on the workspace's `sms` channel row: config holds the sender (an
E.164 number, or for India the 6-letter DLT header such as ACMEIN) and the DLT
ids; the encrypted credentials hold the secret Vobiz signs inbound webhooks with.

Replies: Vobiz delivers inbound texts and delivery reports to account-level webhook
subscriptions (POST .../Sms/Webhook/), signed with HMAC-SHA256 of the raw body in
X-Webhook-Signature. A subscription is registered on the workspace's own account
when SMS is saved; India DLT headers are one-way, so they never get replies anyway.
"""

import hashlib
import hmac
import logging
import re
import secrets
import uuid
from dataclasses import dataclass

import httpx
from app.core.config import get_settings
from app.integrations.oauth.http import new_client
from app.services import vobiz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import ChannelSettings, PhoneNumber

logger = logging.getLogger(__name__)

DLT_KEYS = ("dlt_entity_id", "dlt_header_id", "dlt_template_id")
_HEADER = re.compile(r"^[A-Za-z0-9]{3,11}$")
_E164 = re.compile(r"^\+[1-9]\d{6,14}$")
_DLT_ID = re.compile(r"^\d{6,30}$")


class SmsError(Exception):
    """A reason the person setting up SMS (or the sender) can act on."""


@dataclass(frozen=True)
class SmsAccount:
    auth_id: str
    auth_token: str
    own: bool  # the workspace's own Vobiz account, not CallPlus's


async def account_for(db: AsyncSession, tenant_id: uuid.UUID) -> SmsAccount | None:
    own = await vobiz.get_credentials(db, tenant_id)
    if own and own.get("auth_id") and own.get("auth_token"):
        return SmsAccount(own["auth_id"], own["auth_token"], True)
    # CallPlus's own account only sends for workspaces using a number CallPlus provides:
    # Vobiz refuses any sender that is not registered on the account doing the sending.
    platform = vobiz.platform_credentials()
    if platform and await _has_platform_number(db, tenant_id):
        return SmsAccount(platform["auth_id"], platform["auth_token"], False)
    return None


async def _has_platform_number(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    return (
        await db.execute(
            select(PhoneNumber.id)
            .where(PhoneNumber.tenant_id == tenant_id, PhoneNumber.platform_owned.is_(True))
            .limit(1)
        )
    ).first() is not None


def normalize_sender(value: str | None) -> str:
    """An E.164 number (+919812345678) or a DLT sender header (ACMEIN)."""
    raw = re.sub(r"[\s\-()]", "", value or "")
    if not raw:
        raise SmsError("Enter the sender: your SMS number in +country format, or your 6-letter DLT header.")
    if raw.startswith("+") or raw.isdigit():
        number = raw if raw.startswith("+") else f"+{raw}"
        if not _E164.match(number):
            raise SmsError("That sending number doesn't look right. Use the +country format, e.g. +14155550100.")
        return number
    if not _HEADER.match(raw):
        raise SmsError("A sender header is 3 to 11 letters or digits, such as ACMEIN.")
    return raw.upper()


def is_header(sender: str) -> bool:
    return not sender.startswith("+")


def clean_dlt(config: dict) -> dict:
    out: dict = {}
    for key in DLT_KEYS:
        value = re.sub(r"\s", "", str(config.get(key) or ""))
        if not value:
            continue
        if not _DLT_ID.match(value):
            label = key.replace("dlt_", "DLT ").replace("_id", " ID").replace("_", " ")
            raise SmsError(f"The {label} should be the number from your DLT portal (digits only).")
        out[key] = value
    return out


async def sms_settings(db: AsyncSession, tenant_id: uuid.UUID) -> ChannelSettings | None:
    return (
        await db.execute(
            select(ChannelSettings).where(ChannelSettings.tenant_id == tenant_id, ChannelSettings.channel == "sms")
        )
    ).scalar_one_or_none()


async def default_sender(db: AsyncSession, tenant_id: uuid.UUID) -> str | None:
    """The saved sender, else the workspace's first phone number."""
    row = await sms_settings(db, tenant_id)
    sender = (row.config or {}).get("from_number") if row is not None else None
    if sender:
        return sender
    number = (
        await db.execute(select(PhoneNumber.e164_number).where(PhoneNumber.tenant_id == tenant_id).limit(1))
    ).scalar_one_or_none()
    return number


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = {}
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        err = err.get("message")
    message = str((body.get("message") if isinstance(body, dict) else None) or err or "").strip()
    code = response.status_code
    lowered = message.lower()
    if code == 401:
        return "Vobiz did not accept the Auth ID and Auth Token. Connect Vobiz again under Integrations."
    if "kyc" in lowered:
        return "Vobiz needs your account's KYC finished before it sends SMS. Complete it at console.vobiz.ai."
    if "not a number or sender id registered" in lowered:
        return "This sender is not registered on the Vobiz account. Use a number or DLT header from console.vobiz.ai."
    if "opted out" in lowered:
        return "This person has opted out of SMS from you."
    if "dlt" in lowered or "template" in lowered:
        return f"Vobiz refused it over DLT details: {message}. The text must match your registered template."
    if code == 429:
        return "Vobiz's sending limit was reached. Try again in a little while."
    if code in (502, 503):
        return "Vobiz couldn't route this SMS right now. Try again in a moment."
    return f"Vobiz refused the SMS: {message}" if message else f"Vobiz refused the SMS ({code})."


async def send(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    to: str,
    from_: str | None,
    body: str,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Sends one SMS and returns Vobiz's message id. Raises SmsError."""
    account = await account_for(db, tenant_id)
    if account is None:
        raise SmsError("Connect your Vobiz account under Integrations to send SMS.")
    row = await sms_settings(db, tenant_id)
    config = dict(row.config or {}) if row is not None else {}
    sender = from_ or config.get("from_number") or await default_sender(db, tenant_id)
    if not sender:
        raise SmsError("Choose who SMS comes from under Integrations > SMS.")
    payload: dict = {
        "from": sender,
        "to": [vobiz.to_e164(to)],
        "text": body,
        "idempotencyKey": uuid.uuid4().hex,
    }
    dlt = {k: v for k, v in config.items() if k in DLT_KEYS and v}
    if dlt.get("dlt_entity_id"):
        payload["dltEntityId"] = dlt["dlt_entity_id"]
    if dlt.get("dlt_header_id"):
        payload["dltHeaderId"] = dlt["dlt_header_id"]
    if dlt.get("dlt_template_id"):
        payload["dltTemplateId"] = dlt["dlt_template_id"]
    if is_header(sender) and payload["to"][0].startswith("+91") and not dlt.get("dlt_entity_id"):
        raise SmsError("SMS to Indian numbers needs your DLT entity ID and template ID. Add them under Integrations > SMS.")

    url = f"{vobiz._api_base()}/api/v1/Account/{account.auth_id}/Sms/Message/"
    own = client is None
    http = client or new_client(timeout=15)
    try:
        response = await http.post(url, json=payload, headers=vobiz._auth_headers(account.auth_id, account.auth_token))
    except httpx.HTTPError as exc:
        raise SmsError("We couldn't reach Vobiz. Please try again in a moment.") from exc
    finally:
        if own:
            await http.aclose()
    if response.status_code >= 400:
        raise SmsError(_error_text(response))
    try:
        data = response.json()
    except ValueError:
        data = {}
    message_id = data.get("id") or data.get("messageId") or data.get("message_uuid")
    if isinstance(message_id, list):
        message_id = message_id[0] if message_id else None
    return str(message_id or f"vobiz-{uuid.uuid4().hex}")


# ---------------------------------------------------------------- inbound webhooks


def webhook_url(public_key: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/api/v1/webhooks/vobiz/sms/{public_key}"


def signature_ok(secret: str, raw_body: bytes, signature: str | None) -> bool:
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def new_webhook_secret() -> str:
    return secrets.token_urlsafe(32)


async def register_webhook(
    account: SmsAccount, *, url: str, secret: str, client: httpx.AsyncClient | None = None
) -> str | None:
    """Subscribes `url` to inbound texts and delivery reports on the workspace's own
    account. Best effort: returns Vobiz's subscription id, or None on failure."""
    endpoint = f"{vobiz._api_base()}/api/v1/Account/{account.auth_id}/Sms/Webhook/"
    own = client is None
    http = client or new_client(timeout=15)
    try:
        response = await http.post(
            endpoint,
            json={"url": url, "secret": secret, "events": ["message.received", "message.delivered", "message.failed"]},
            headers=vobiz._auth_headers(account.auth_id, account.auth_token),
        )
    except httpx.HTTPError:
        logger.warning("vobiz sms webhook registration failed", exc_info=True)
        return None
    finally:
        if own:
            await http.aclose()
    if response.status_code >= 400:
        logger.warning("vobiz sms webhook registration refused (%s)", response.status_code)
        return None
    try:
        data = response.json()
    except ValueError:
        data = {}
    return str(data.get("id") or "") or "registered"
