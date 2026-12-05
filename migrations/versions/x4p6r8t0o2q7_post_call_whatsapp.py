"""Post-call messages can go out on WhatsApp.

Revision ID: x4p6r8t0o2q7
Revises: w3o5q7s9n1p6
Create Date: 2026-12-05 18:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "x4p6r8t0o2q7"
down_revision: str | None = "w3o5q7s9n1p6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "post_call_settings",
        sa.Column("customer_whatsapp", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("post_call_settings", "customer_whatsapp")
