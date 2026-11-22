"""DB-backed orchestration for telephony_plus: the outbound DND guard,
campaign dispositions, CRM-lead/ticket routing and campaign statistics.
Pure dialer logic lives in app/services/dialer.py."""

import importlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services import dialer
from app.services.credits import is_outside_india
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    BlockedCaller,
    Call,
    CallDirection,
    CallStatus,
    Campaign,
    CampaignContact,
    CampaignContactStatus,
    Customer,
    Ticket,
    TicketPriority,
)
from packages.database.models.telephony_plus import (
    CampaignContactState,
    CampaignDialerSettings,
    CampaignOutcome,
    DndEntry,
)

logger = logging.getLogger(__name__)

CONNECTED = {"answered", "interested", "qualified", "not_interested", "callback", "wrong_number", "dnc"}
RETRYABLE = {"no_answer", "busy", "failed", "voicemail", "abandoned"}
DISPOSITIONS = sorted(CONNECTED | RETRYABLE)


async def table_exists(db: AsyncSession, name: str) -> bool:
    conn = await db.connection()
    return await conn.run_sync(lambda sync_conn: inspect(sync_conn).has_table(name))


# --- outbound guard ------------------------------------------------------------


@dataclass(frozen=True)
class DialDecision:
    allowed: bool
    reason: str | None = None


# Reasons that only mean "not now": the contact stays queued and is looked at again on a later pass.
DEFER_REASONS = ("outside_call_window", "daily_cap", "weekly_cap")


async def calls_to_number_since(
    db: AsyncSession, tenant_id: uuid.UUID, phone: str, since: datetime
) -> int:
    """Outbound calls the workspace has placed to this number since `since`. A call that failed
    before it connected to anyone does not count."""
    return (
        await db.execute(
            select(func.count())
            .select_from(Call)
            .where(
                Call.tenant_id == tenant_id,
                Call.direction == CallDirection.OUTBOUND,
                Call.to_number == phone,
                Call.status != CallStatus.FAILED,
                Call.created_at >= since,
            )
        )
    ).scalar_one()


async def check_outbound_allowed(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    phone: str,
    *,
    now: datetime | None = None,
    quiet_hours: tuple[str, str] | None = None,
    window: tuple[str, str] | None = None,
    tz_name: str | None = None,
    max_per_day: int | None = None,
    max_per_week: int | None = None,
) -> DialDecision:
    """Blocklist + dnd_registry always; quiet hours / call window when the
    caller passes them (campaigns do; one-off manual calls only get DND).
    `max_per_day` / `max_per_week` cap how many calls this number has already had from
    the workspace in the last 24 hours / 7 days, across every campaign and retry."""
    if is_outside_india(phone):
        return DialDecision(False, "not_india")

    blocked = (
        await db.execute(
            select(BlockedCaller.id).where(
                BlockedCaller.tenant_id == tenant_id, BlockedCaller.e164_number == phone
            )
        )
    ).first()
    if blocked:
        return DialDecision(False, "blocked")

    if await table_exists(db, "dnd_registry"):
        dnd = (
            await db.execute(
                select(DndEntry.id).where(
                    DndEntry.tenant_id == tenant_id, DndEntry.e164_number == phone
                )
            )
        ).first()
        if dnd:
            return DialDecision(False, "dnd")

    if max_per_day is not None or max_per_week is not None:
        moment = now or datetime.now(UTC)
        for limit, span, reason in (
            (max_per_day, timedelta(days=1), "daily_cap"),
            (max_per_week, timedelta(days=7), "weekly_cap"),
        ):
            if limit is not None and await calls_to_number_since(db, tenant_id, phone, moment - span) >= limit:
                return DialDecision(False, reason)

    if quiet_hours or window:
        now = now or datetime.now(UTC)
        zone = tz_name or "Asia/Kolkata"
        start, end = window or ("00:00", "00:00")
        q_start, q_end = quiet_hours or (None, None)
        if not dialer.can_call_now(
            now, tz_name=zone, window_start=start, window_end=end, quiet_start=q_start, quiet_end=q_end
        ):
            return DialDecision(False, "outside_call_window")
    return DialDecision(True)


# --- dispositions / stats ------------------------------------------------------------


async def get_dialer_settings(
    db: AsyncSession, campaign_id: uuid.UUID
) -> CampaignDialerSettings | None:
    if not await table_exists(db, "campaign_dialer_settings"):
        return None
    return (
        await db.execute(
            select(CampaignDialerSettings).where(CampaignDialerSettings.campaign_id == campaign_id)
        )
    ).scalar_one_or_none()


async def get_or_create_state(
    db: AsyncSession, campaign: Campaign, contact: CampaignContact
) -> CampaignContactState:
    state = (
        await db.execute(
            select(CampaignContactState).where(CampaignContactState.contact_id == contact.id)
        )
    ).scalar_one_or_none()
    if state is None:
        state = CampaignContactState(
            tenant_id=campaign.tenant_id, campaign_id=campaign.id, contact_id=contact.id, attempts=0
        )
        db.add(state)
        await db.flush()
    return state


async def _route_qualified(
    db: AsyncSession,
    campaign: Campaign,
    customer: Customer | None,
    *,
    owner_user_id: uuid.UUID | None,
    call_id: uuid.UUID | None,
) -> dict | None:
    """A qualified lead goes to the CRM when that module exists at runtime
    (model importable AND table present), otherwise to a high-priority ticket."""
    if customer is None:
        return None
    try:
        crm = importlib.import_module("packages.database.models.crm")
        lead_model = crm.CrmLead
    except (ImportError, AttributeError):
        lead_model = None

    if lead_model is not None and await table_exists(db, "crm_leads"):
        lead = lead_model(
            tenant_id=campaign.tenant_id,
            name=customer.name,
            email=customer.email,
            phone=customer.phone,
            customer_id=customer.id,
            owner_user_id=owner_user_id,
            source_call_id=call_id,
            source=f"campaign:{campaign.name}"[:80],
        )
        db.add(lead)
        await db.flush()
        return {"type": "crm_lead", "id": str(lead.id)}

    ticket = Ticket(
        tenant_id=campaign.tenant_id,
        customer_id=customer.id,
        assigned_to_user_id=owner_user_id,
        subject=f"Qualified lead from campaign '{campaign.name}'"[:255],
        priority=TicketPriority.HIGH,
    )
    db.add(ticket)
    await db.flush()
    from app.services.operations import apply_sla_safely

    await apply_sla_safely(db, campaign.tenant_id, ticket)
    return {"type": "ticket", "id": str(ticket.id)}


async def record_disposition(
    db: AsyncSession,
    campaign: Campaign,
    contact: CampaignContact,
    *,
    disposition: str,
    settings_row: CampaignDialerSettings | None,
    source: str = "manual",
    notes: str | None = None,
    callback_at: datetime | None = None,
    qualified: bool = False,
    call_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> CampaignOutcome:
    """Stores the outcome and moves the contact: connected -> completed,
    callback -> pending at callback_at, retryable -> pending after the retry
    schedule (or failed once attempts are exhausted), dnc -> DND registry."""
    now = datetime.now(UTC)
    qualified = qualified or disposition == "qualified"
    state = await get_or_create_state(db, campaign, contact)
    state.last_disposition = disposition
    if call_id is not None:
        state.last_processed_call_id = call_id

    outcome = CampaignOutcome(
        tenant_id=campaign.tenant_id,
        campaign_id=campaign.id,
        contact_id=contact.id,
        call_id=call_id,
        disposition=disposition,
        source=source,
        qualified=qualified,
        notes=notes,
        callback_at=callback_at,
    )
    db.add(outcome)

    max_attempts = settings_row.max_attempts if settings_row else 3
    schedule = list(settings_row.retry_schedule_minutes) if settings_row else [60]
    result = dict(contact.result or {})
    result["disposition"] = disposition

    if disposition == "callback":
        when = callback_at or now + timedelta(hours=1)
        state.next_attempt_at = when
        contact.status = CampaignContactStatus.PENDING
    elif disposition in RETRYABLE:
        if state.attempts < max_attempts:
            state.next_attempt_at = now + timedelta(
                minutes=dialer.retry_delay_minutes(schedule, state.attempts)
            )
            contact.status = CampaignContactStatus.PENDING
        else:
            state.next_attempt_at = None
            contact.status = CampaignContactStatus.FAILED
    else:
        state.next_attempt_at = None
        contact.status = CampaignContactStatus.COMPLETED

    customer = await db.get(Customer, contact.customer_id)
    if disposition == "dnc" and customer is not None and customer.phone:
        exists = (
            await db.execute(
                select(DndEntry.id).where(
                    DndEntry.tenant_id == campaign.tenant_id,
                    DndEntry.e164_number == customer.phone,
                )
            )
        ).first()
        if not exists:
            db.add(
                DndEntry(
                    tenant_id=campaign.tenant_id,
                    e164_number=customer.phone,
                    source="campaign_dnc",
                    note=f"campaign {campaign.name}",
                )
            )

    if qualified and "lead" not in result:
        lead = await _route_qualified(
            db,
            campaign,
            customer,
            owner_user_id=settings_row.route_qualified_to_user_id if settings_row else user_id,
            call_id=call_id,
        )
        if lead:
            result["lead"] = lead

    contact.result = result
    await db.flush()
    return outcome


_AUTO_DISPOSITION = {
    CallStatus.COMPLETED: "answered",
    CallStatus.NO_ANSWER: "no_answer",
    CallStatus.FAILED: "failed",
}


async def reconcile_finished_calls(
    db: AsyncSession, campaign: Campaign, settings_row: CampaignDialerSettings | None
) -> int:
    """Turns terminal calls into auto dispositions (once per call) so retries
    and stats work without an agent touching every contact."""
    rows = (
        await db.execute(
            select(CampaignContactState, CampaignContact)
            .join(CampaignContact, CampaignContact.id == CampaignContactState.contact_id)
            .where(
                CampaignContactState.campaign_id == campaign.id,
                CampaignContactState.last_call_id.is_not(None),
            )
        )
    ).all()
    processed = 0
    for state, contact in rows:
        if state.last_call_id == state.last_processed_call_id:
            continue
        call = await db.get(Call, state.last_call_id)
        if call is None or call.status not in _AUTO_DISPOSITION:
            continue
        already = (
            await db.execute(
                select(CampaignOutcome.id).where(
                    CampaignOutcome.contact_id == contact.id,
                    CampaignOutcome.call_id == call.id,
                )
            )
        ).first()
        if already:
            state.last_processed_call_id = call.id
            continue
        await record_disposition(
            db,
            campaign,
            contact,
            disposition=_AUTO_DISPOSITION[call.status],
            settings_row=settings_row,
            source="auto",
            call_id=call.id,
        )
        processed += 1
    return processed


async def dialer_snapshot(
    db: AsyncSession, campaign: Campaign, settings_row: CampaignDialerSettings, now: datetime
) -> dict:
    """Live numbers next_batch needs."""
    call_rows = (
        await db.execute(
            select(Call.status, func.count())
            .join(CampaignContactState, CampaignContactState.last_call_id == Call.id)
            .where(CampaignContactState.campaign_id == campaign.id)
            .group_by(Call.status)
        )
    ).all()
    by_status = {status: count for status, count in call_rows}
    ringing = by_status.get(CallStatus.QUEUED, 0) + by_status.get(CallStatus.RINGING, 0)
    in_progress = by_status.get(CallStatus.IN_PROGRESS, 0)

    outcome_rows = (
        await db.execute(
            select(CampaignOutcome.disposition, func.count())
            .where(CampaignOutcome.campaign_id == campaign.id)
            .group_by(CampaignOutcome.disposition)
        )
    ).all()
    counts = {disp: n for disp, n in outcome_rows}
    attempts = sum(counts.values())
    answered = sum(n for d, n in counts.items() if d in CONNECTED)
    answer_rate, abandon_rate = dialer.answer_and_abandon_rates(
        attempts=attempts, answered=answered, abandoned=counts.get("abandoned", 0)
    )

    daily_remaining = None
    if settings_row.daily_call_limit is not None:
        zone = dialer.safe_zone(settings_row.default_timezone)
        local_midnight = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        dialed_today = (
            await db.execute(
                select(func.count())
                .select_from(Call)
                .join(Customer, Customer.id == Call.customer_id)
                .join(CampaignContact, CampaignContact.customer_id == Customer.id)
                .where(
                    CampaignContact.campaign_id == campaign.id,
                    Call.tenant_id == campaign.tenant_id,
                    Call.direction == CallDirection.OUTBOUND,
                    Call.created_at >= local_midnight,
                )
            )
        ).scalar_one()
        daily_remaining = max(settings_row.daily_call_limit - dialed_today, 0)

    return {
        "ringing": ringing,
        "in_progress": in_progress,
        "answer_rate": answer_rate,
        "abandon_rate": abandon_rate,
        "daily_remaining": daily_remaining,
    }


async def eligible_contacts(
    db: AsyncSession, campaign: Campaign, now: datetime, limit: int = 500
) -> list[tuple[CampaignContact, CampaignContactState | None]]:
    rows = (
        await db.execute(
            select(CampaignContact, CampaignContactState)
            .outerjoin(CampaignContactState, CampaignContactState.contact_id == CampaignContact.id)
            .where(
                CampaignContact.campaign_id == campaign.id,
                CampaignContact.status == CampaignContactStatus.PENDING,
            )
            .order_by(CampaignContact.created_at)
            .limit(limit)
        )
    ).all()
    return [
        (contact, state)
        for contact, state in rows
        if state is None or state.next_attempt_at is None or state.next_attempt_at <= now
    ]


async def campaign_stats(db: AsyncSession, campaign: Campaign) -> dict:
    status_rows = (
        await db.execute(
            select(CampaignContact.status, func.count())
            .where(CampaignContact.campaign_id == campaign.id)
            .group_by(CampaignContact.status)
        )
    ).all()
    contacts_by_status = {s.value: n for s, n in status_rows}

    disp_rows = (
        await db.execute(
            select(CampaignOutcome.disposition, func.count())
            .where(CampaignOutcome.campaign_id == campaign.id)
            .group_by(CampaignOutcome.disposition)
        )
    ).all()
    dispositions = {d: n for d, n in disp_rows}
    attempts = sum(dispositions.values())
    answered = sum(n for d, n in dispositions.items() if d in CONNECTED)
    qualified = (
        await db.execute(
            select(func.count())
            .select_from(CampaignOutcome)
            .where(CampaignOutcome.campaign_id == campaign.id, CampaignOutcome.qualified.is_(True))
        )
    ).scalar_one()
    avg_duration = (
        await db.execute(
            select(func.avg(Call.duration_seconds))
            .join(CampaignOutcome, CampaignOutcome.call_id == Call.id)
            .where(CampaignOutcome.campaign_id == campaign.id, Call.duration_seconds.is_not(None))
        )
    ).scalar_one()
    scheduled_retries = (
        await db.execute(
            select(func.count())
            .select_from(CampaignContactState)
            .where(
                CampaignContactState.campaign_id == campaign.id,
                CampaignContactState.next_attempt_at.is_not(None),
            )
        )
    ).scalar_one()
    total = sum(contacts_by_status.values())
    return {
        "campaign_id": str(campaign.id),
        "total_contacts": total,
        "contacts_by_status": contacts_by_status,
        "attempts": attempts,
        "dispositions": dispositions,
        "answered": answered,
        "answer_rate": round(answered / attempts, 4) if attempts else 0.0,
        "abandon_rate": round(dispositions.get("abandoned", 0) / answered, 4) if answered else 0.0,
        "qualified": qualified,
        "qualified_rate": round(qualified / answered, 4) if answered else 0.0,
        "avg_call_seconds": round(float(avg_duration), 1) if avg_duration is not None else None,
        "scheduled_retries": scheduled_retries,
        "completion_rate": round(
            (contacts_by_status.get("completed", 0) + contacts_by_status.get("failed", 0)) / total,
            4,
        )
        if total
        else 0.0,
    }
