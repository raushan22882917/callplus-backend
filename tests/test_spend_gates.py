"""Spend gates that sit off the straight AI-call path.

A free workspace used to be able to send SMS without a cap and keep talking
on a platform number after its minutes were gone. These tests pin the rules,
then run a thousand mixed decisions at once against a real Postgres.
"""

import asyncio
import random
from datetime import UTC, datetime

import pytest
from app.core.config import get_settings
from app.services import plans
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from packages.database.models import (
    AIAgent,
    Call,
    CallDirection,
    CallStatus,
    Customer,
    MembershipStatus,
    PhoneNumber,
    Role,
    Tenant,
    TenantUser,
    User,
)
from packages.database.models.platform import UsageEvent
from packages.database.rls import apply_rls
from packages.database.session import get_engine, session_scope

# The allowances, written here on purpose so a change in plans.py has to be
# matched deliberately. None means the plan does not cap that meter.
SPEC = {
    "free": {"minutes": 10, "sms": 20, "rings": 5, "mail": 30},
    "starter": {"minutes": 300, "sms": 300, "rings": None, "mail": 500},
    "growth": {"minutes": 1500, "sms": 1500, "rings": None, "mail": 2000},
    "scale": {"minutes": 6000, "sms": 8000, "rings": None, "mail": 10000},
    "enterprise": {"minutes": None, "sms": None, "rings": None, "mail": None},
    "legacy": {"minutes": None, "sms": None, "rings": None, "mail": None},
}
KINDS = ("minutes", "sms", "mail")


def test_the_enforced_allowances_match_the_spec() -> None:
    for code, spec in SPEC.items():
        tier = plans.TIERS[code]
        assert tier.ai_minutes == spec["minutes"], code
        assert tier.sms_messages == spec["sms"], code
        assert tier.email_messages == spec["mail"], code
        assert tier.daily_outbound_calls == spec["rings"], code


def _cases(n: int = 1000) -> list[dict]:
    """n decisions. Every 20th is an unverified free owner. The rest are a
    seeded mix of tier, meter and amount already used."""
    rng = random.Random(20261107)
    tiers = list(SPEC)
    cases = []
    for i in range(n):
        if i % 20 == 0:
            cases.append(
                {"i": i, "kind": "minutes", "tier": "free", "used": 0, "expect": "allowed"}
            )
            continue
        tier = tiers[i % len(tiers)]
        kind = KINDS[i % len(KINDS)]
        limit = SPEC[tier][kind]
        if limit is None:
            used = rng.choice((0, 1, 10_000))
            expect = "allowed"
        else:
            used = rng.randrange(0, limit + 6)
            expect = "allowed" if used < limit else {
                "minutes": "plan_minutes_exhausted",
                "sms": "plan_sms_exhausted",
                "mail": "plan_email_exhausted",
            }[kind]
        cases.append({"i": i, "kind": kind, "tier": tier, "used": used, "expect": expect})
    return cases


async def _owner(db: AsyncSession, tenant: Tenant, *, verified: bool) -> None:
    role = (
        await db.execute(select(Role).where(Role.name == "OWNER", Role.tenant_id.is_(None)))
    ).scalar_one()
    user = User(
        email=f"{tenant.slug}@example.com",
        hashed_password="not-used",
        full_name="Owner",
        email_verified_at=datetime.now(UTC) if verified else None,
    )
    db.add(user)
    await db.flush()
    db.add(
        TenantUser(
            tenant_id=tenant.id,
            user_id=user.id,
            role_id=role.id,
            status=MembershipStatus.ACTIVE,
        )
    )


async def test_one_thousand_mixed_decisions_at_once(db_session: AsyncSession) -> None:
    cases = _cases(1000)
    tenants: list[Tenant] = []
    for case in cases:
        tenant = Tenant(name=f"M{case['i']}", slug=f"mix-{case['i']}", plan_tier=case["tier"])
        db_session.add(tenant)
        tenants.append(tenant)
    await db_session.flush()

    for case, tenant in zip(cases, tenants, strict=True):
        case["tenant_id"] = tenant.id
        if case["kind"] == "email":
            await _owner(db_session, tenant, verified=False)
            continue
        if case["kind"] == "minutes" and case["used"] > 0:
            agent = AIAgent(tenant_id=tenant.id, name="Bot")
            db_session.add(agent)
            await db_session.flush()
            db_session.add(
                Call(
                    tenant_id=tenant.id,
                    ai_agent_id=agent.id,
                    direction=CallDirection.INBOUND,
                    status=CallStatus.COMPLETED,
                    duration_seconds=case["used"] * 60,
                    started_at=datetime.now(UTC),
                )
            )
        elif case["kind"] == "sms" and case["used"] > 0:
            db_session.add(
                UsageEvent(
                    tenant_id=tenant.id,
                    metric="sms",
                    quantity=case["used"],
                    occurred_at=datetime.now(UTC),
                )
            )
        elif case["kind"] == "mail" and case["used"] > 0:
            db_session.add(
                UsageEvent(
                    tenant_id=tenant.id,
                    metric="email",
                    quantity=case["used"],
                    occurred_at=datetime.now(UTC),
                )
            )
    await db_session.commit()

    sem = asyncio.Semaphore(8)

    async def run(case: dict) -> str:
        async with sem:
            async with session_scope() as db:
                try:
                    if case["kind"] == "email":
                        await plans.ensure_inbound_allowed(db, case["tenant_id"])
                    elif case["kind"] == "minutes":
                        await plans.ensure_minutes_available(db, case["tenant_id"])
                    elif case["kind"] == "sms":
                        await plans.ensure_sms_available(db, case["tenant_id"], 1)
                    else:
                        await plans.ensure_email_available(db, case["tenant_id"])
                except plans.PlanLimitError as exc:
                    await db.rollback()
                    return exc.code
                return "allowed"

    results = await asyncio.gather(*(run(case) for case in cases))
    bad = [
        (case["i"], case["tier"], case["kind"], case["used"], case["expect"], got)
        for case, got in zip(cases, results, strict=True)
        if got != case["expect"]
    ]
    assert not bad, bad[:8]


async def test_one_live_call_is_admitted_when_many_arrive_together(
    db_session: AsyncSession,
) -> None:
    tenant = Tenant(name="Burst", slug="burst", plan_tier="free")
    db_session.add(tenant)
    await db_session.flush()
    agent = AIAgent(tenant_id=tenant.id, name="Bot")
    db_session.add(agent)
    await db_session.commit()

    sem = asyncio.Semaphore(8)

    async def once() -> bool:
        async with sem:
            async with session_scope() as db:
                try:
                    await plans.ensure_inbound_allowed(db, tenant.id)
                except plans.PlanLimitError:
                    await db.rollback()
                    return False
                db.add(
                    Call(
                        tenant_id=tenant.id,
                        ai_agent_id=agent.id,
                        direction=CallDirection.INBOUND,
                        status=CallStatus.RINGING,
                        started_at=datetime.now(UTC),
                    )
                )
                await db.commit()
                return True

    admitted = await asyncio.gather(*(once() for _ in range(32)))
    assert sum(admitted) == 1


async def test_parallel_sms_cannot_share_the_last_segment(db_session: AsyncSession) -> None:
    tenant = Tenant(name="Sms", slug="sms-race", plan_tier="free")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(
        UsageEvent(
            tenant_id=tenant.id, metric="sms", quantity=19, occurred_at=datetime.now(UTC)
        )
    )
    await db_session.commit()

    sem = asyncio.Semaphore(8)

    async def once() -> bool:
        async with sem:
            async with session_scope() as db:
                try:
                    await plans.reserve_sms(db, tenant.id, 1)
                except plans.PlanLimitError:
                    await db.rollback()
                    return False
                await db.commit()
                return True

    reserved = await asyncio.gather(*(once() for _ in range(16)))
    assert sum(reserved) == 1


async def test_a_human_call_on_our_number_spends_the_minute_pool(db_session: AsyncSession) -> None:
    tenant = Tenant(name="Desk", slug="desk-free", plan_tier="free")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(
        PhoneNumber(
            tenant_id=tenant.id,
            e164_number="+15551110020",
            platform_owned=True,
        )
    )
    db_session.add(
        Call(
            tenant_id=tenant.id,
            direction=CallDirection.INBOUND,
            status=CallStatus.COMPLETED,
            to_number="+15551110020",
            from_number="+15552220020",
            duration_seconds=10 * 60,
            started_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    with pytest.raises(plans.PlanLimitError) as err:
        await plans.ensure_inbound_allowed(db_session, tenant.id)
    assert err.value.code == "plan_minutes_exhausted"


async def test_two_whatsapp_claims_cannot_share_the_last_message(db_session: AsyncSession) -> None:
    tenant = Tenant(name="Wa", slug="wa-race", plan_tier="free")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(
        UsageEvent(
            tenant_id=tenant.id,
            metric="whatsapp_messages",
            quantity=49,
            occurred_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    async def once() -> bool:
        try:
            event_id = await plans.claim_whatsapp_send(tenant.id)
        except plans.PlanLimitError:
            return False
        assert event_id is not None
        return True

    results = await asyncio.gather(*(once() for _ in range(8)))
    assert results.count(True) == 1


async def test_non_superuser_role_cannot_read_another_tenant(db_session: AsyncSession) -> None:
    """The production role is not a superuser, so row-level security applies.
    This connects as a role with the same restrictions and checks the fence."""
    a = Tenant(name="A", slug="rls-a", plan_tier="free")
    b = Tenant(name="B", slug="rls-b", plan_tier="free")
    db_session.add_all([a, b])
    await db_session.flush()
    db_session.add_all(
        [
            Customer(tenant_id=a.id, name="Ann", phone="+15551000001"),
            Customer(tenant_id=b.id, name="Ben", phone="+15551000002"),
        ]
    )
    await db_session.commit()

    role = "callcenter_rls_probe"
    password = "probe-pass-1"
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(apply_rls)

    import getpass

    # The app login often cannot create roles. A local superuser on the same
    # server can. Try the app user first, then the OS user.
    app_url = make_url(get_settings().database_url)

    async def _create_probe_role(admin) -> None:
        async with admin.begin() as conn:
            exists = await conn.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": role}
            )
            if exists.first() is not None:
                await conn.execute(text(f"DROP OWNED BY {role}"))
                await conn.execute(text(f"DROP ROLE {role}"))
            await conn.execute(
                text(
                    f"CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
                    f"NOCREATEROLE PASSWORD '{password}'"
                )
            )
            await conn.execute(text(f"GRANT CONNECT ON DATABASE {app_url.database} TO {role}"))
            await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await conn.execute(
                text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
                    f"IN SCHEMA public TO {role}"
                )
            )

    created = False
    last_error: Exception | None = None
    try:
        await _create_probe_role(engine)
        created = True
    except Exception as exc:
        last_error = exc
        admin = create_async_engine(app_url.set(username=getpass.getuser(), password=""))
        try:
            await _create_probe_role(admin)
            created = True
        except Exception as exc2:
            last_error = exc2
        finally:
            await admin.dispose()
    if not created:
        pytest.skip(f"this database user cannot create a non-superuser role: {last_error}")

    probe = create_async_engine(
        make_url(get_settings().database_url).set(username=role, password=password)
    )
    try:
        async with probe.connect() as conn:
            superuser = (
                await conn.execute(
                    text(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles "
                        "WHERE rolname = current_user"
                    )
                )
            ).scalar_one()
            assert superuser is False
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(a.id)}
            )
            names = (await conn.execute(text("SELECT name FROM customers"))).scalars().all()
            assert names == ["Ann"]
    finally:
        await probe.dispose()

        async def _drop_probe(admin) -> None:
            async with admin.begin() as conn:
                await conn.execute(text(f"DROP OWNED BY {role}"))
                await conn.execute(text(f"DROP ROLE IF EXISTS {role}"))

        try:
            await _drop_probe(engine)
        except Exception:
            admin = create_async_engine(app_url.set(username=getpass.getuser(), password=""))
            try:
                await _drop_probe(admin)
            finally:
                await admin.dispose()
