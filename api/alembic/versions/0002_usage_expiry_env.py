"""Add daily_usage table, sessions.expires_at index, and events.env column.

Revision ID: 0002_usage_expiry_env
Revises: 0001_initial_schema
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_usage_expiry_env"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "daily_usage",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column(
            "requests",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "units",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("day", "provider", name="pk_daily_usage"),
    )
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"], unique=False)
    op.add_column(
        "events",
        sa.Column(
            "env",
            sa.Text(),
            server_default=sa.text("'local'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("events", "env")
    op.drop_index("ix_sessions_expires_at", table_name="sessions")
    op.drop_table("daily_usage")
