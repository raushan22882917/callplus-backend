"""Phone numbers CallPlus provides from the platform's own Exotel account.

The super admin connects the platform's Exotel account once (EXOTEL_PLATFORM_* settings, see
app/services/exotel.py). A workspace on a paid plan asks for a number; a super admin picks one of
the platform's free ExoPhones and assigns it, which creates an ordinary PhoneNumber row with
platform_owned = True. Calls on it stream to the platform's address and go out on the platform's
credentials, and are charged the normal call rate (not the own-line rate). A workspace may still
connect its own Exotel account and register its own ExoPhones as before.

Emails here are best effort: a failure is logged and never fails the request.
"""

import html
import logging
import re
import uuid
from datetime import UTC, datetime

from app.core.audit import log_audit_event
from app.core.config import get_settings
from app.integrations.email_client import send_email
from app.services import exotel, plans
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, NumberRequest, PhoneNumber, Tenant, User

logger = logging.getLogger(__name__)

PENDING, ASSIGNED, DECLINED, CANCELLED = "pending", "assigned", "declined", "cancelled"
STATUSES = (PENDING, ASSIGNED, DECLINED, CANCELLED)
_INDIAN_E164 = re.compile(r"^\+91\d{10}$")


def setup_steps(stream_url: str | None) -> list[str]:
    address = stream_url or "the stream address shown here (set EXOTEL_PLATFORM_STREAM_KEY first)"
    return [
        "In the platform's Exotel account, open App Bazaar and create one flow for every ExoPhone "
        "CallPlus provides.",
        f"Add a Voicebot applet with this URL: {address}. Keep the sample rate at 8000.",
        "Add a Hangup applet after the Voicebot applet.",
        "Attach every ExoPhone you will assign to workspaces to this flow.",
        "Copy the flow's App ID (next to it in App Bazaar) into EXOTEL_PLATFORM_APP_ID on the "
        "server, so AI calls can go out from these numbers.",
        "To record calls, turn on recording in the flow (each workspace's recording setting "
        "still decides whether the recording is kept).",
    ]


# ---- emails ----------------------------------------------------------------------------------


def _admin_emails() -> list[str]:
    return sorted(
        {e.strip().lower() for e in get_settings().platform_admin_emails.split(",") if e.strip()}
    )


async def _send_quietly(to: list[str], subject: str, body: str) -> None:
    for email in to:
        try:
            await send_email(to_email=email, subject=subject, html_body=body)
        except Exception:
            logger.warning("number request email %r to %s failed", subject, email, exc_info=True)


async def notify_admins_of_request(
    tenant: Tenant, requester: User | None, note: str | None
) -> None:
    to = _admin_emails()
    if not to:
        return
    who = html.escape(requester.email) if requester else "a member"
    body = (
        f"<p>{html.escape(tenant.name)} ({html.escape(tenant.slug)}, plan "
        f"{html.escape(tenant.plan_tier or 'legacy')}) asked for a phone number. "
        f"Requested by {who}.</p>"
        + (f"<p>Note: {html.escape(note)}</p>" if note else "")
        + f'<p><a href="{get_settings().frontend_base_url}/admin">Open the admin area</a>'
        " to assign one.</p>"
    )
    await _send_quietly(to, f"Phone number request from {tenant.name}", body)


async def _notify_requester(
    db: AsyncSession, request: NumberRequest, subject: str, message: str
) -> None:
    if request.requested_by_user_id is None:
        return
    user = await db.get(User, request.requested_by_user_id)
    if user is None or not user.is_active:
        return
    await _send_quietly([user.email], subject, f"<p>{html.escape(message)}</p>")


# ---- shared validation -----------------------------------------------------------------------


def normalise(raw: str) -> str:
    e164 = exotel.to_e164(raw)
    if not _INDIAN_E164.match(e164):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Give an Indian number such as +918000000002."
        )
    return e164


async def platform_exophones() -> tuple[list[str] | None, str | None]:
    """(ExoPhones on the platform's Exotel account, None if they could not be read; the reason)."""
    try:
        return [n["e164"] for n in await exotel.list_platform_numbers()], None
    except exotel.ExotelError as exc:
        return None, str(exc)


async def assign_number(
    db: AsyncSession,
    *,
    tenant: Tenant,
    e164: str,
    ai_agent_id: uuid.UUID | None,
    actor_user_id: uuid.UUID,
    request_id: uuid.UUID | None = None,
) -> PhoneNumber:
    """Creates the platform-owned number in this workspace after every check, and an audit event.
    Does not commit. The number must be on the platform's Exotel account; when Exotel cannot be
    reached it must at least be a well-formed +91 number."""
    if not exotel.platform_configured():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "The platform's Exotel account is not configured. Missing: "
            + ", ".join(exotel.platform_missing()),
        )
    e164 = normalise(e164)
    available, reason = await platform_exophones()
    if available is not None and e164 not in available:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "That number is not on the platform's Exotel account.",
        )
    if available is None:
        logger.warning("assigning %s without checking Exotel's list: %s", e164, reason)
    taken = (
        await db.execute(select(PhoneNumber.id).where(PhoneNumber.e164_number == e164))
    ).first()
    if taken is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "That number is already assigned.")
    try:
        await plans.ensure_can_create(db, tenant.id, "phone_numbers")
    except plans.PlanLimitError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, exc.message) from exc
    if ai_agent_id is not None:
        agent = (
            await db.execute(
                select(AIAgent.id).where(AIAgent.id == ai_agent_id, AIAgent.tenant_id == tenant.id)
            )
        ).first()
        if agent is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "That AI agent is not in this workspace."
            )
    number = PhoneNumber(
        tenant_id=tenant.id,
        e164_number=e164,
        provider=exotel.PROVIDER,
        platform_owned=True,
        ai_agent_id=ai_agent_id,
    )
    db.add(number)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "That number is already assigned.") from exc
    await log_audit_event(
        db,
        tenant_id=tenant.id,
        actor_user_id=actor_user_id,
        action="phone_number.platform_assigned",
        resource_type="phone_number",
        resource_id=number.id,
        extra={
            "e164": e164,
            "request_id": str(request_id) if request_id else None,
            "checked_against_exotel": available is not None,
            "by_platform_admin": True,
        },
    )
    return number


async def resolve_assigned(
    db: AsyncSession, request: NumberRequest, number: PhoneNumber, actor_user_id: uuid.UUID
) -> None:
    request.status = ASSIGNED
    request.phone_number_id = number.id
    request.resolved_by_user_id = actor_user_id
    request.resolved_at = datetime.now(UTC)


async def email_assigned(db: AsyncSession, request: NumberRequest, e164: str) -> None:
    await _notify_requester(
        db,
        request,
        "Your CallPlus phone number is ready",
        f"Your phone number {e164} is ready. Open Phone numbers in CallPlus to choose the AI "
        "agent that answers it.",
    )


async def email_declined(db: AsyncSession, request: NumberRequest) -> None:
    reason = f" Note from CallPlus: {request.admin_note}" if request.admin_note else ""
    await _notify_requester(
        db,
        request,
        "Your CallPlus phone number request",
        "We could not assign a phone number for your request this time." + reason,
    )


async def numbers_by_id(db: AsyncSession, ids: list[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    wanted = [i for i in ids if i]
    if not wanted:
        return {}
    rows = await db.execute(
        select(PhoneNumber.id, PhoneNumber.e164_number).where(PhoneNumber.id.in_(wanted))
    )
    return {row.id: row.e164_number for row in rows.all()}
