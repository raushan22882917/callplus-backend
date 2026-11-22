import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.api.v1.telephony_plus import router as telephony_plus_router
from app.main import app
from app.services import dialer
from app.services import telephony_plus as svc
from app.worker import campaign_tasks
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    Call,
    CallDirection,
    CallStatus,
    Campaign,
    CampaignChannel,
    CampaignContact,
    CampaignContactStatus,
    CampaignStatus,
    ConsentRecord,
    Customer,
    PhoneNumber,
    Ticket,
)
from packages.database.models.telephony_plus import (  # noqa: F401 — registers tables
    CampaignContactState,
    CampaignDialerSettings,
    CampaignOutcome,
    DndEntry,
)

if not any(getattr(r, "path", "").startswith("/api/v1/telephony_plus") for r in app.routes):
    app.include_router(telephony_plus_router, prefix="/api/v1")

BASE = "/api/v1/telephony_plus"


# --- dialer.next_batch ---------------------------------------------------------------------


def test_preview_never_autodials() -> None:
    assert dialer.next_batch(
        mode="preview", available_agents=5, in_flight=0, answer_rate=0.5,
        max_concurrent=10, remaining_contacts=100,
    ) == 0  # fmt: skip


def test_progressive_is_one_call_per_free_agent_minus_in_flight() -> None:
    kwargs = dict(mode="progressive", answer_rate=0.3, max_concurrent=50, remaining_contacts=100)
    assert dialer.next_batch(available_agents=4, in_flight=0, **kwargs) == 4
    assert dialer.next_batch(available_agents=4, in_flight=3, **kwargs) == 1
    assert dialer.next_batch(available_agents=4, in_flight=9, **kwargs) == 0
    assert dialer.next_batch(available_agents=0, in_flight=0, **kwargs) == 0


def test_power_uses_pacing_ratio_and_respects_caps() -> None:
    kwargs = dict(mode="power", answer_rate=0.3, pacing_ratio=2.5, remaining_contacts=100)
    assert dialer.next_batch(available_agents=4, in_flight=0, max_concurrent=50, **kwargs) == 10
    assert dialer.next_batch(available_agents=4, in_flight=4, max_concurrent=50, **kwargs) == 6
    assert dialer.next_batch(available_agents=4, in_flight=0, max_concurrent=7, **kwargs) == 7
    assert dialer.next_batch(
        available_agents=4, in_flight=0, max_concurrent=50, **{**kwargs, "remaining_contacts": 3}
    ) == 3  # fmt: skip
    assert dialer.next_batch(
        available_agents=4, in_flight=0, max_concurrent=50, daily_remaining=2, **kwargs
    ) == 2  # fmt: skip


def test_predictive_ratio_follows_answer_rate_and_backs_off_on_abandons() -> None:
    kwargs = dict(
        mode="predictive", pacing_ratio=1.0, max_concurrent=100, remaining_contacts=100,
        abandon_rate_cap=0.03, available_agents=10, in_flight=0,
    )  # fmt: skip
    assert dialer.next_batch(answer_rate=0.5, abandon_rate=0.0, **kwargs) == 20  # ratio 2
    assert dialer.next_batch(answer_rate=0.25, abandon_rate=0.0, **kwargs) == 40  # ratio 4 (max)
    assert dialer.next_batch(answer_rate=0.01, abandon_rate=0.0, **kwargs) == 40  # clamped
    # near the cap: ratio 2 -> 1.5
    assert dialer.next_batch(answer_rate=0.5, abandon_rate=0.026, **kwargs) == 15
    # at/over the cap: fall back to 1:1
    assert dialer.next_batch(answer_rate=0.5, abandon_rate=0.03, **kwargs) == 10


def test_rates_from_outcomes() -> None:
    assert dialer.answer_and_abandon_rates(attempts=10, answered=4, abandoned=1) == (0.4, 0.25)
    assert dialer.answer_and_abandon_rates(attempts=0, answered=0, abandoned=0) == (0.3, 0.0)


def test_timezone_from_country_code_state_and_explicit() -> None:
    assert dialer.timezone_for_contact("+919876543210") == "Asia/Kolkata"
    assert dialer.timezone_for_contact("+442071234567") == "Europe/London"
    assert dialer.timezone_for_contact("+14155550123", extra={"state": "ca"}) == "America/Los_Angeles"
    assert dialer.timezone_for_contact("+14155550123") == "America/New_York"
    assert dialer.timezone_for_contact("+919876543210", extra={"timezone": "Asia/Dubai"}) == "Asia/Dubai"
    assert dialer.timezone_for_contact("+919876543210", extra={"timezone": "Nope/Zone"}) == "Asia/Kolkata"
    assert dialer.timezone_for_contact("12345", default="UTC") == "UTC"


def test_quiet_hours_and_call_window_per_timezone() -> None:
    # 2026-03-10 15:00 UTC == 20:30 IST (inside 9-21) == 08:00 in New York... (EDT 11:00)
    now = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
    kw = dict(window_start="09:00", window_end="21:00", quiet_start="21:00", quiet_end="09:00")
    assert dialer.can_call_now(now, tz_name="Asia/Kolkata", **kw)
    # 16:00 UTC == 21:30 IST: past 9pm -> blocked by window and quiet hours
    assert not dialer.can_call_now(now + timedelta(hours=1), tz_name="Asia/Kolkata", **kw)
    # 03:00 UTC == 08:30 IST: before 9am
    assert not dialer.can_call_now(datetime(2026, 3, 10, 3, 0, tzinfo=UTC), tz_name="Asia/Kolkata", **kw)
    assert dialer.can_call_now(datetime(2026, 3, 10, 3, 30, tzinfo=UTC), tz_name="Asia/Kolkata", **kw)
    # same instant is fine in New York
    assert dialer.can_call_now(now + timedelta(hours=1), tz_name="America/New_York", **kw)
    # overnight window semantics
    assert dialer.in_window(dialer.parse_hhmm("23:30"), "21:00", "09:00")
    assert dialer.in_window(dialer.parse_hhmm("08:59"), "21:00", "09:00")
    assert not dialer.in_window(dialer.parse_hhmm("12:00"), "21:00", "09:00")


def test_retry_delay_repeats_last_entry() -> None:
    schedule = [10, 60]
    assert [dialer.retry_delay_minutes(schedule, n) for n in (1, 2, 3, 9)] == [10, 60, 60, 60]
    assert dialer.retry_delay_minutes([], 1) == 60


# --- API flows ---------------------------------------------------------------------------


async def _signup(client: AsyncClient, slug: str) -> dict:
    resp = await client.post(
        "/api/v1/auth/signup",
        json={
            "company_name": slug.title(),
            "tenant_slug": slug,
            "full_name": "Owner",
            "email": f"owner@{slug}.com",
            "password": "supersecret1",
        },
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _tenant_id(db: AsyncSession, slug: str) -> uuid.UUID:
    from packages.database.models import Tenant

    return (await db.execute(select(Tenant.id).where(Tenant.slug == slug))).scalar_one()


async def test_dnd_registry_and_outbound_guard(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _signup(client, "dnd-co")
    tenant_id = await _tenant_id(db_session, "dnd-co")

    assert (await client.post(f"{BASE}/dnd", headers=headers, json={"e164_number": "+919811111111"})).status_code == 201
    assert (await client.post(f"{BASE}/dnd", headers=headers, json={"e164_number": "+919811111111"})).status_code == 409
    assert len((await client.get(f"{BASE}/dnd", headers=headers)).json()) == 1

    check = await client.post(
        f"{BASE}/dnd/check", headers=headers,
        json={"e164_number": "+919811111111", "enforce_quiet_hours": False},
    )  # fmt: skip
    assert check.json() == {"allowed": False, "reason": "dnd"}

    decision = await svc.check_outbound_allowed(db_session, tenant_id, "+919811111111")
    assert (decision.allowed, decision.reason) == (False, "dnd")
    assert (await svc.check_outbound_allowed(db_session, tenant_id, "+919822222222")).allowed

    from packages.database.models import BlockedCaller

    db_session.add(BlockedCaller(tenant_id=tenant_id, e164_number="+919833333333"))
    await db_session.commit()
    assert (await svc.check_outbound_allowed(db_session, tenant_id, "+919833333333")).reason == "blocked"

    # TRAI quiet hours 21:00-09:00 in the contact's timezone
    night = datetime(2026, 3, 10, 17, 0, tzinfo=UTC)  # 22:30 IST
    morning = datetime(2026, 3, 10, 5, 0, tzinfo=UTC)  # 10:30 IST
    kw = dict(quiet_hours=("21:00", "09:00"), window=("00:00", "00:00"), tz_name="Asia/Kolkata")
    assert (await svc.check_outbound_allowed(db_session, tenant_id, "+919844444444", now=night, **kw)).reason == "outside_call_window"
    assert (await svc.check_outbound_allowed(db_session, tenant_id, "+919844444444", now=morning, **kw)).allowed

    entry_id = (await client.get(f"{BASE}/dnd", headers=headers)).json()[0]["id"]
    assert (await client.delete(f"{BASE}/dnd/{entry_id}", headers=headers)).status_code == 204


# --- SIP trunks --------------------------------------------------------------------------------------


# --- campaigns: dialer, dispositions, stats, CSV -----------------------------------------------------


async def _campaign_with_contacts(
    db: AsyncSession, slug: str, phones: list[str], extras: dict[str, dict] | None = None
) -> tuple[Campaign, list[CampaignContact]]:
    tenant_id = await _tenant_id(db, slug)
    db.add(PhoneNumber(tenant_id=tenant_id, e164_number="+15559990000"))
    campaign = Campaign(
        tenant_id=tenant_id, name="Spring", channel=CampaignChannel.VOICE, status=CampaignStatus.RUNNING
    )
    db.add(campaign)
    await db.flush()
    contacts = []
    for phone in phones:
        customer = Customer(
            tenant_id=tenant_id, name=f"C {phone}", phone=phone, extra=(extras or {}).get(phone, {})
        )
        db.add(customer)
        await db.flush()
        contact = CampaignContact(tenant_id=tenant_id, campaign_id=campaign.id, customer_id=customer.id)
        db.add(contact)
        db.add(
            ConsentRecord(
                tenant_id=tenant_id,
                customer_id=customer.id,
                subject_phone=phone,
                purpose="marketing",
                status="granted",
                source="test",
                granted_at=datetime.now(UTC),
            )
        )
        contacts.append(contact)
    await db.commit()
    return campaign, contacts


@pytest.fixture
def fake_dialer_io(monkeypatch: pytest.MonkeyPatch):
    placed: list[str] = []
    rescheduled: list[dict] = []

    async def fake_place(db, campaign, phone_number, customer):
        call = Call(
            tenant_id=campaign.tenant_id,
            customer_id=customer.id,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.RINGING,
            from_number="+15559990000",
            to_number=customer.phone,
        )
        db.add(call)
        await db.flush()
        placed.append(customer.phone)
        return call

    monkeypatch.setattr(campaign_tasks, "_place_campaign_call", fake_place)
    monkeypatch.setattr(
        campaign_tasks.run_campaign_task, "apply_async", lambda **kw: rescheduled.append(kw)
    )
    return placed, rescheduled


async def test_dialer_pass_paces_enforces_dnd_and_windows_then_retries(
    client: AsyncClient, db_session: AsyncSession, fake_dialer_io
) -> None:
    placed, rescheduled = fake_dialer_io
    await _signup(client, "dial-co")
    phones = ["+919800000001", "+919800000002", "+919800000003", "+919800000004", "+919800000005"]
    campaign, contacts = await _campaign_with_contacts(db_session, "dial-co", phones)
    db_session.add(DndEntry(tenant_id=campaign.tenant_id, e164_number=phones[0]))
    ds = CampaignDialerSettings(
        tenant_id=campaign.tenant_id, campaign_id=campaign.id, mode="progressive",
        max_concurrent=2, call_window_start="00:00", call_window_end="00:00",
        quiet_hours_start="00:00", quiet_hours_end="00:00", retry_schedule_minutes=[30], max_attempts=2,
    )  # fmt: skip
    db_session.add(ds)
    await db_session.commit()

    await campaign_tasks._run_dialer_pass(db_session, campaign, ds, PhoneNumber(e164_number="+15559990000"))

    # DND contact skipped; progressive with max_concurrent=2 places only two calls
    assert placed == [phones[1], phones[2]]
    assert len(rescheduled) == 1 and rescheduled[0]["countdown"] == campaign_tasks.DIALER_POLL_SECONDS
    await db_session.refresh(contacts[0])
    assert contacts[0].status == CampaignContactStatus.FAILED and contacts[0].result == {"skipped": "dnd"}

    # a second pass while both calls are ringing places nothing
    await campaign_tasks._run_dialer_pass(db_session, campaign, ds, PhoneNumber(e164_number="+15559990000"))
    assert placed == [phones[1], phones[2]]

    # first call connects, second never answers -> dispositions + retry scheduled
    by_phone = {
        c.to_number: c for c in (await db_session.execute(select(Call))).scalars().all()
    }
    by_phone[phones[1]].status = CallStatus.COMPLETED
    by_phone[phones[1]].duration_seconds = 42
    by_phone[phones[2]].status = CallStatus.NO_ANSWER
    await db_session.commit()
    await campaign_tasks._run_dialer_pass(db_session, campaign, ds, PhoneNumber(e164_number="+15559990000"))

    outcomes = {
        o.disposition
        for o in (await db_session.execute(select(CampaignOutcome))).scalars().all()
    }
    assert outcomes == {"answered", "no_answer"}
    await db_session.refresh(contacts[1])
    await db_session.refresh(contacts[2])
    assert contacts[1].status == CampaignContactStatus.COMPLETED
    assert contacts[2].status == CampaignContactStatus.PENDING  # retry after 30 minutes
    state = (
        await db_session.execute(
            select(CampaignContactState).where(CampaignContactState.contact_id == contacts[2].id)
        )
    ).scalar_one()
    assert state.next_attempt_at is not None
    assert timedelta(minutes=29) < state.next_attempt_at - datetime.now(UTC) <= timedelta(minutes=30)
    assert len(placed) == 4  # the freed slots were used for the next contacts in that pass


async def test_dialer_fails_contacts_outside_india_and_dials_the_rest(
    client: AsyncClient, db_session: AsyncSession, fake_dialer_io
) -> None:
    placed, _ = fake_dialer_io
    await _signup(client, "tz-co")
    in_india, in_nyc = "+919800000011", "+14155550111"
    campaign, contacts = await _campaign_with_contacts(
        db_session, "tz-co", [in_india, in_nyc], extras={in_nyc: {"state": "NY"}}
    )
    ds = CampaignDialerSettings(
        tenant_id=campaign.tenant_id, campaign_id=campaign.id, mode="power", pacing_ratio=2.0,
        max_concurrent=10, call_window_start="09:00", call_window_end="21:00",
        quiet_hours_start="21:00", quiet_hours_end="09:00",
    )  # fmt: skip
    db_session.add(ds)
    await db_session.commit()

    # Freeze "now" at a moment when it is day in India. The New York number is refused, not deferred.
    fixed = datetime(2026, 7, 1, 6, 0, tzinfo=UTC)  # 11:30 IST, 02:00 EDT

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    import app.worker.campaign_tasks as ct

    ct_datetime = ct.datetime
    ct.datetime = FrozenDatetime
    try:
        await campaign_tasks._run_dialer_pass(db_session, campaign, ds, PhoneNumber(e164_number="+15559990000"))
    finally:
        ct.datetime = ct_datetime
    assert placed == [in_india]
    await db_session.refresh(contacts[1])
    assert contacts[1].status == CampaignContactStatus.FAILED  # not an Indian number: never dialled


async def test_disposition_callback_qualified_dnc_stats_and_csv(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _signup(client, "disp-co")
    campaign, contacts = await _campaign_with_contacts(
        db_session, "disp-co", ["+919800000021", "+919800000022", "+919800000023"]
    )
    cid = campaign.id

    put = await client.put(
        f"{BASE}/campaigns/{cid}/dialer-settings", headers=headers,
        json={"mode": "predictive", "max_concurrent": 8, "retry_schedule_minutes": [15, 60]},
    )  # fmt: skip
    assert put.status_code == 200 and put.json()["configured"] is True
    got = (await client.get(f"{BASE}/campaigns/{cid}/dialer-settings", headers=headers)).json()
    assert got["mode"] == "predictive" and got["retry_schedule_minutes"] == [15, 60]
    assert (
        await client.put(
            f"{BASE}/campaigns/{cid}/dialer-settings", headers=headers, json={"call_window_start": "9am"}
        )
    ).status_code == 422

    url = lambda c: f"{BASE}/campaigns/{cid}/contacts/{c.id}/disposition"  # noqa: E731
    cb_at = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    assert (await client.post(url(contacts[0]), headers=headers, json={"disposition": "callback"})).status_code == 422
    r = await client.post(url(contacts[0]), headers=headers, json={"disposition": "callback", "callback_at": cb_at, "notes": "=bad()"})
    assert r.status_code == 201, r.text
    q = await client.post(url(contacts[1]), headers=headers, json={"disposition": "qualified", "notes": "wants demo"})
    assert q.status_code == 201 and q.json()["qualified"] is True
    d = await client.post(url(contacts[2]), headers=headers, json={"disposition": "dnc"})
    assert d.status_code == 201

    await db_session.refresh(contacts[0])
    assert contacts[0].status == CampaignContactStatus.PENDING
    state = (
        await db_session.execute(select(CampaignContactState).where(CampaignContactState.contact_id == contacts[0].id))
    ).scalar_one()
    assert state.next_attempt_at is not None

    # qualified lead -> CRM lead when crm tables exist, else a ticket (both are valid, one must exist)
    await db_session.refresh(contacts[1])
    lead = contacts[1].result["lead"]
    if lead["type"] == "ticket":
        assert (await db_session.execute(select(Ticket))).scalars().first() is not None
    assert lead["type"] in {"ticket", "crm_lead"}

    dnd = (await client.get(f"{BASE}/dnd", headers=headers)).json()
    assert [e["e164_number"] for e in dnd] == ["+919800000023"]

    stats = (await client.get(f"{BASE}/campaigns/{cid}/stats", headers=headers)).json()
    assert stats["attempts"] == 3 and stats["qualified"] == 1
    assert stats["dispositions"] == {"callback": 1, "qualified": 1, "dnc": 1}
    assert stats["answered"] == 3 and stats["scheduled_retries"] == 1
    assert stats["total_contacts"] == 3

    export = await client.get(f"{BASE}/campaigns/{cid}/export.csv", headers=headers)
    assert export.status_code == 200 and export.headers["content-type"].startswith("text/csv")
    lines = export.text.strip().splitlines()
    assert lines[0].startswith("contact_id,name,phone")
    assert len(lines) == 4
    assert "'=bad()" in export.text  # formula injection neutralised
    assert "+919800000022" in export.text and "qualified" in export.text

    outcomes = (await client.get(f"{BASE}/campaigns/{cid}/outcomes", headers=headers)).json()
    assert len(outcomes) == 3

    # other tenants cannot touch it
    other = await _signup(client, "disp-other")
    assert (await client.get(f"{BASE}/campaigns/{cid}/stats", headers=other)).status_code == 404


async def test_preview_next_skips_dnd_contacts(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _signup(client, "prev-co")
    campaign, contacts = await _campaign_with_contacts(db_session, "prev-co", ["+919800000031", "+919800000032"])
    db_session.add(DndEntry(tenant_id=campaign.tenant_id, e164_number="+919800000031"))
    await db_session.commit()
    await client.put(
        f"{BASE}/campaigns/{campaign.id}/dialer-settings", headers=headers,
        json={"mode": "preview", "call_window_start": "00:00", "call_window_end": "00:00",
              "quiet_hours_start": "00:00", "quiet_hours_end": "00:00"},
    )  # fmt: skip
    nxt = (await client.get(f"{BASE}/campaigns/{campaign.id}/preview-next", headers=headers)).json()
    assert nxt["phone"] == "+919800000032"


async def test_a_contact_who_never_agreed_is_not_dialed(
    client: AsyncClient, db_session: AsyncSession, fake_dialer_io
) -> None:
    placed, _rescheduled = fake_dialer_io
    await _signup(client, "consent-co")
    campaign, contacts = await _campaign_with_contacts(db_session, "consent-co", ["+919800000041"])
    consent = (
        await db_session.execute(
            select(ConsentRecord).where(ConsentRecord.tenant_id == campaign.tenant_id)
        )
    ).scalar_one()
    await db_session.delete(consent)
    ds = CampaignDialerSettings(
        tenant_id=campaign.tenant_id,
        campaign_id=campaign.id,
        mode="progressive",
        max_concurrent=2,
        call_window_start="00:00",
        call_window_end="00:00",
        quiet_hours_start="00:00",
        quiet_hours_end="00:00",
    )
    db_session.add(ds)
    await db_session.commit()
    await campaign_tasks._run_dialer_pass(
        db_session, campaign, ds, PhoneNumber(e164_number="+15559990000")
    )
    assert placed == []
    await db_session.refresh(contacts[0])
    assert contacts[0].result == {"skipped": "no_consent"}


# --- per-customer call caps ----------------------------------------------------------------------


async def _earlier_calls(db: AsyncSession, tenant_id: uuid.UUID, phone: str, ages: list[timedelta]) -> None:
    for age in ages:
        call = Call(
            tenant_id=tenant_id,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.COMPLETED,
            from_number="+15559990000",
            to_number=phone,
        )
        db.add(call)
        await db.flush()
        call.created_at = datetime.now(UTC) - age
    await db.commit()


async def test_per_customer_caps_count_calls_across_campaigns(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _signup(client, "cap-co")
    tenant_id = await _tenant_id(db_session, "cap-co")
    phone = "+919855555555"
    # two calls today, one three days ago, one nine days ago (outside both spans)
    await _earlier_calls(
        db_session, tenant_id, phone,
        [timedelta(hours=1), timedelta(hours=5), timedelta(days=3), timedelta(days=9)],
    )  # fmt: skip

    assert (await svc.check_outbound_allowed(db_session, tenant_id, phone)).allowed  # no caps given
    assert (await svc.check_outbound_allowed(db_session, tenant_id, phone, max_per_day=3)).allowed
    day = await svc.check_outbound_allowed(db_session, tenant_id, phone, max_per_day=2)
    assert (day.allowed, day.reason) == (False, "daily_cap")
    week = await svc.check_outbound_allowed(db_session, tenant_id, phone, max_per_day=5, max_per_week=3)
    assert (week.allowed, week.reason) == (False, "weekly_cap")
    assert (await svc.check_outbound_allowed(db_session, tenant_id, phone, max_per_week=4)).allowed
    assert (await svc.check_outbound_allowed(db_session, tenant_id, "+919866666666", max_per_day=1)).allowed
    assert "daily_cap" in svc.DEFER_REASONS and "weekly_cap" in svc.DEFER_REASONS


async def test_dialer_defers_a_contact_who_reached_the_daily_cap(
    client: AsyncClient, db_session: AsyncSession, fake_dialer_io
) -> None:
    placed, _ = fake_dialer_io
    await _signup(client, "cap-dial-co")
    phones = ["+919877000001", "+919877000002"]
    campaign, contacts = await _campaign_with_contacts(db_session, "cap-dial-co", phones)
    await _earlier_calls(db_session, campaign.tenant_id, phones[0], [timedelta(hours=2)])
    ds = CampaignDialerSettings(
        tenant_id=campaign.tenant_id, campaign_id=campaign.id, mode="progressive",
        max_concurrent=5, call_window_start="00:00", call_window_end="00:00",
        quiet_hours_start="00:00", quiet_hours_end="00:00", per_customer_daily_cap=1,
    )  # fmt: skip
    db_session.add(ds)
    await db_session.commit()

    await campaign_tasks._run_dialer_pass(db_session, campaign, ds, PhoneNumber(e164_number="+15559990000"))

    assert placed == [phones[1]]  # the capped contact was not called...
    await db_session.refresh(contacts[0])
    # ...and stays queued for a later day
    assert contacts[0].status == CampaignContactStatus.PENDING
    assert contacts[0].result in (None, {})


async def test_calls_to_numbers_outside_india_are_refused(client: AsyncClient, db_session: AsyncSession) -> None:
    await _signup(client, "india-only-co")
    tenant_id = await _tenant_id(db_session, "india-only-co")

    for number in ("+14155550123", "+971501234567", "+447911123456"):
        decision = await svc.check_outbound_allowed(db_session, tenant_id, number)
        assert (decision.allowed, decision.reason) == (False, "not_india"), number
    for number in ("+919876543210", "9876543210", "web"):
        assert (await svc.check_outbound_allowed(db_session, tenant_id, number)).allowed, number
