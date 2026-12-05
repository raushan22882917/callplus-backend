"""Each WhatsApp number gets its own health answer, so one expired number never marks the others broken."""

import uuid

from app.core.crypto import encrypt_secret
from app.services import connection_health as health
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Tenant, WhatsAppAccount


async def test_each_number_has_its_own_answer_and_the_page_wide_one_counts_them(db_session: AsyncSession, monkeypatch) -> None:
    tenant = Tenant(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db_session.add(tenant)
    await db_session.flush()
    ids = {}
    for n in ("111", "222"):
        acc = WhatsAppAccount(tenant_id=tenant.id, phone_number_id=n, waba_id="w1", display_phone_number=f"+91{n}",
                              encrypted_access_token=encrypt_secret(f"tok-{n}"))
        db_session.add(acc)
        await db_session.flush()
        ids[n] = acc.id
    await db_session.commit()
    outcomes = {"tok-111": (health.WORKING, "Meta accepted this number."), "tok-222": (health.FAILED, "Meta did not accept the access token.")}

    def fake(waba, phone, token):
        async def probe():
            return outcomes[token]

        return probe

    monkeypatch.setattr(health, "_whatsapp", fake)
    result = {r["id"]: r for r in (await health.check_all(db_session, tenant.id))["results"]}
    assert result[f"whatsapp:{ids['111']}"]["state"] == health.WORKING
    assert result[f"whatsapp:{ids['222']}"]["state"] == health.FAILED
    assert result["whatsapp"]["state"] == health.FAILED
    assert result["whatsapp"]["message"].startswith("1 of 2 numbers work.")
