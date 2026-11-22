"""Forgetting call audio. CallPlus does not delete audio held by the carrier;
"delete" removes our own stored link to it, so the recording can no longer be
played or exported from here."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession


async def delete_provider_recording(db: AsyncSession, tenant_id: uuid.UUID, url: str | None) -> bool:
    """True when the caller may drop its link to the recording. Always true now:
    nothing is held anywhere CallPlus has to clean up first."""
    return True
