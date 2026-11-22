"""Workspaces request a phone number from the platform's own Exotel account.

Revision ID: w3o5q7s9n1p6
Revises: v2n4p6r8m0o5
Create Date: 2026-11-22 18:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from packages.database.rls import _enable

revision: str = "w3o5q7s9n1p6"
down_revision: str | None = "v2n4p6r8m0o5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "number_requests",
        sa.Column("requested_by_user_id", sa.UUID(), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("admin_note", sa.String(length=500), nullable=True),
        sa.Column("phone_number_id", sa.UUID(), nullable=True),
        sa.Column("resolved_by_user_id", sa.UUID(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["requested_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["phone_number_id"], ["phone_numbers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["resolved_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_number_requests_tenant_id"), "number_requests", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_number_requests_status_created",
        "number_requests",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_number_requests_one_pending",
        "number_requests",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    # Tables made after the first row-level-security migration are not covered by it, so protect
    # this one here.
    _enable(op.get_bind(), "number_requests", "tenant_id", nullable_rows_readable=True)


def downgrade() -> None:
    op.drop_index("uq_number_requests_one_pending", table_name="number_requests")
    op.drop_index("ix_number_requests_status_created", table_name="number_requests")
    op.drop_index(op.f("ix_number_requests_tenant_id"), table_name="number_requests")
    op.drop_table("number_requests")
