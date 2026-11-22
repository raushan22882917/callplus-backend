"""telephony_plus: the DND registry, campaign dialer settings, campaign
analytics/outcomes/preview and CSV export. All endpoints are tenant-authenticated
(require_permission)."""

import csv
import io
import uuid
from datetime import UTC, datetime

from app.core.audit import log_audit_event
from app.core.deps import RequestContext, get_db, require_permission
from app.core.exceptions import NotFoundError
from app.core.permissions import Permissions
from app.schemas import telephony_plus as schemas
from app.services import dialer, privacy
from app.services import telephony_plus as svc
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    Call,
    Campaign,
    CampaignContact,
    Customer,
)
from packages.database.models.telephony_plus import (
    CampaignDialerSettings,
    CampaignOutcome,
    DndEntry,
)

router = APIRouter(prefix="/telephony_plus", tags=["telephony-plus"])

READ = Permissions.CALLS_READ
WRITE = Permissions.SETTINGS_MANAGE


async def _commit(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A record with these values already exists") from exc


# --- DND registry -----------------------------------------------------------------------


@router.get("/dnd", response_model=list[schemas.DndRead])
async def list_dnd(
    limit: int = Query(default=200, le=1000),
    offset: int = Query(default=0, ge=0),
    ctx: RequestContext = Depends(require_permission(READ)),
    db: AsyncSession = Depends(get_db),
) -> list[DndEntry]:
    result = await db.execute(
        select(DndEntry)
        .where(DndEntry.tenant_id == ctx.tenant_id)
        .order_by(DndEntry.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


@router.post("/dnd", response_model=schemas.DndRead, status_code=201)
async def add_dnd(
    payload: schemas.DndCreate,
    ctx: RequestContext = Depends(require_permission(WRITE)),
    db: AsyncSession = Depends(get_db),
) -> DndEntry:
    entry = DndEntry(tenant_id=ctx.tenant_id, e164_number=payload.e164_number, note=payload.note)
    db.add(entry)
    await _commit(db)
    await db.refresh(entry)
    return entry


@router.delete("/dnd/{entry_id}", status_code=204)
async def remove_dnd(
    entry_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(WRITE)),
    db: AsyncSession = Depends(get_db),
) -> Response:
    entry = await db.get(DndEntry, entry_id)
    if entry is None or entry.tenant_id != ctx.tenant_id:
        raise NotFoundError("DND entry not found")
    await db.delete(entry)
    await _commit(db)
    return Response(status_code=204)


@router.post("/dnd/check", response_model=schemas.DndCheckResponse)
async def check_dnd(
    payload: schemas.DndCheckRequest,
    ctx: RequestContext = Depends(require_permission(READ)),
    db: AsyncSession = Depends(get_db),
) -> schemas.DndCheckResponse:
    """Would an outbound call to this number be allowed right now? Applies the
    blocklist, DND registry and (default) TRAI 9pm-9am quiet hours in the
    number's own timezone."""
    kwargs: dict = {}
    if payload.enforce_quiet_hours:
        kwargs = {
            "quiet_hours": ("21:00", "09:00"),
            "tz_name": payload.timezone or dialer.timezone_for_contact(payload.e164_number),
        }
    decision = await svc.check_outbound_allowed(db, ctx.tenant_id, payload.e164_number, **kwargs)
    return schemas.DndCheckResponse(allowed=decision.allowed, reason=decision.reason)


# --- campaign dialer ---------------------------------------------------------------------------


async def _campaign(db: AsyncSession, tenant_id: uuid.UUID, campaign_id: uuid.UUID) -> Campaign:
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None or campaign.tenant_id != tenant_id:
        raise NotFoundError("Campaign not found")
    return campaign


def _settings_response(
    campaign_id: uuid.UUID, row: CampaignDialerSettings | None
) -> dict:
    base = schemas.DialerSettingsBase().model_dump()
    if row is None:
        return {"configured": False, "id": None, "campaign_id": campaign_id, **base}
    data = {key: getattr(row, key) for key in base}
    return {"configured": True, "id": row.id, "campaign_id": campaign_id, **data}


@router.get("/campaigns/{campaign_id}/dialer-settings")
async def get_dialer_settings(
    campaign_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_READ)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await _campaign(db, ctx.tenant_id, campaign_id)
    row = await svc.get_dialer_settings(db, campaign_id)
    return _settings_response(campaign_id, row)


@router.put("/campaigns/{campaign_id}/dialer-settings")
async def put_dialer_settings(
    campaign_id: uuid.UUID,
    payload: schemas.DialerSettingsWrite,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await _campaign(db, ctx.tenant_id, campaign_id)
    row = await svc.get_dialer_settings(db, campaign_id)
    data = payload.model_dump()
    if row is None:
        row = CampaignDialerSettings(tenant_id=ctx.tenant_id, campaign_id=campaign_id, **data)
        db.add(row)
    else:
        for key, value in data.items():
            setattr(row, key, value)
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action="campaign.dialer_settings_updated",
        resource_type="campaign",
        resource_id=campaign_id,
        extra={"mode": payload.mode},
    )
    await _commit(db)
    await db.refresh(row)
    return _settings_response(campaign_id, row)


@router.get("/campaigns/{campaign_id}/stats")
async def campaign_stats(
    campaign_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_READ)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    campaign = await _campaign(db, ctx.tenant_id, campaign_id)
    stats = await svc.campaign_stats(db, campaign)
    stats["status"] = campaign.status.value
    return stats


@router.get("/campaigns/{campaign_id}/outcomes", response_model=list[schemas.OutcomeRead])
async def list_outcomes(
    campaign_id: uuid.UUID,
    limit: int = Query(default=100, le=1000),
    offset: int = Query(default=0, ge=0),
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[CampaignOutcome]:
    await _campaign(db, ctx.tenant_id, campaign_id)
    result = await db.execute(
        select(CampaignOutcome)
        .where(CampaignOutcome.campaign_id == campaign_id, CampaignOutcome.tenant_id == ctx.tenant_id)
        .order_by(CampaignOutcome.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


@router.post(
    "/campaigns/{campaign_id}/contacts/{contact_id}/disposition",
    response_model=schemas.OutcomeRead,
    status_code=201,
)
async def set_disposition(
    campaign_id: uuid.UUID,
    contact_id: uuid.UUID,
    payload: schemas.DispositionCreate,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> CampaignOutcome:
    """Agent-captured outcome. `callback` schedules a retry at callback_at,
    `qualified` routes the lead to the CRM (or a ticket), `dnc` adds the
    number to the DND registry."""
    campaign = await _campaign(db, ctx.tenant_id, campaign_id)
    contact = await db.get(CampaignContact, contact_id)
    if contact is None or contact.campaign_id != campaign.id or contact.tenant_id != ctx.tenant_id:
        raise NotFoundError("Campaign contact not found")
    if payload.call_id is not None:
        call = await db.get(Call, payload.call_id)
        if call is None or call.tenant_id != ctx.tenant_id:
            raise NotFoundError("Call not found")
    settings_row = await svc.get_dialer_settings(db, campaign_id)
    outcome = await svc.record_disposition(
        db,
        campaign,
        contact,
        disposition=payload.disposition,
        settings_row=settings_row,
        source="manual",
        notes=payload.notes,
        callback_at=payload.callback_at,
        qualified=payload.qualified,
        call_id=payload.call_id,
        user_id=ctx.user_id,
    )
    await _commit(db)
    await db.refresh(outcome)
    return outcome


@router.get("/campaigns/{campaign_id}/preview-next", response_model=schemas.PreviewContact | None)
async def preview_next(
    campaign_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_READ)),
    db: AsyncSession = Depends(get_db),
) -> schemas.PreviewContact | None:
    """Preview mode: the next contact an agent may dial right now (due, allowed
    by DND and inside the call window in the contact's timezone)."""
    campaign = await _campaign(db, ctx.tenant_id, campaign_id)
    settings_row = await svc.get_dialer_settings(db, campaign_id)
    now = datetime.now(UTC)
    for contact, state in await svc.eligible_contacts(db, campaign, now, limit=200):
        customer = await db.get(Customer, contact.customer_id)
        if customer is None or not customer.phone:
            continue
        zone = dialer.timezone_for_contact(
            customer.phone,
            extra=customer.extra,
            default=settings_row.default_timezone if settings_row else "Asia/Kolkata",
        )
        decision = await svc.check_outbound_allowed(
            db,
            ctx.tenant_id,
            customer.phone,
            now=now,
            tz_name=zone,
            window=(
                (settings_row.call_window_start, settings_row.call_window_end)
                if settings_row
                else ("09:00", "21:00")
            ),
            quiet_hours=(
                (settings_row.quiet_hours_start, settings_row.quiet_hours_end)
                if settings_row
                else ("21:00", "09:00")
            ),
            max_per_day=settings_row.per_customer_daily_cap if settings_row else None,
            max_per_week=settings_row.per_customer_weekly_cap if settings_row else None,
        )
        if decision.allowed and await privacy.has_outbound_consent(
            db, ctx.tenant_id, customer.phone
        ):
            return schemas.PreviewContact(
                contact_id=contact.id,
                customer_id=customer.id,
                name=customer.name,
                phone=customer.phone,
                timezone=zone,
                attempts=state.attempts if state else 0,
            )
    return None


def _csv_cell(value) -> str:
    text = "" if value is None else str(value)
    # Neutralise spreadsheet formula injection for free text (phones starting
    # with "+<digit>" are legitimate and left alone).
    if text and text[0] in "=@\t\r" or (
        text[:1] in "+-" and not text[1:2].isdigit()
    ):
        return "'" + text
    return text


@router.get("/campaigns/{campaign_id}/export.csv")
async def export_campaign_csv(
    campaign_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CAMPAIGNS_READ)),
    db: AsyncSession = Depends(get_db),
) -> Response:
    campaign = await _campaign(db, ctx.tenant_id, campaign_id)
    rows = (
        await db.execute(
            select(CampaignContact, Customer)
            .join(Customer, Customer.id == CampaignContact.customer_id)
            .where(CampaignContact.campaign_id == campaign.id)
            .order_by(CampaignContact.created_at)
        )
    ).all()
    outcomes = (
        (
            await db.execute(
                select(CampaignOutcome)
                .where(CampaignOutcome.campaign_id == campaign.id)
                .order_by(CampaignOutcome.created_at)
            )
        )
        .scalars()
        .all()
    )
    last_outcome = {o.contact_id: o for o in outcomes}
    attempts = {o.contact_id: 0 for o in outcomes}
    for o in outcomes:
        attempts[o.contact_id] += 1

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "contact_id", "name", "phone", "email", "status", "attempts", "disposition",
            "qualified", "notes", "callback_at", "last_attempt_at", "lead_type", "lead_id",
        ]
    )  # fmt: skip
    for contact, customer in rows:
        outcome = last_outcome.get(contact.id)
        lead = (contact.result or {}).get("lead") or {}
        writer.writerow(
            [
                contact.id,
                _csv_cell(customer.name),
                customer.phone or "",
                _csv_cell(customer.email),
                contact.status.value,
                attempts.get(contact.id, 0),
                outcome.disposition if outcome else "",
                "yes" if outcome and outcome.qualified else "no",
                _csv_cell(outcome.notes if outcome else ""),
                outcome.callback_at.isoformat() if outcome and outcome.callback_at else "",
                contact.attempted_at.isoformat() if contact.attempted_at else "",
                lead.get("type", ""),
                lead.get("id", ""),
            ]
        )
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="campaign-{campaign.id}.csv"'},
    )


@router.get("/meta")
async def telephony_plus_meta(
    ctx: RequestContext = Depends(require_permission(READ)),
) -> dict:
    """Static option lists the UI needs (dispositions, dialer modes)."""
    return {
        "dispositions": svc.DISPOSITIONS,
        "dialer_modes": list(dialer.DIALER_MODES),
        "now": datetime.now(UTC).isoformat(),
        "default_quiet_hours": {"start": "21:00", "end": "09:00"},
    }

