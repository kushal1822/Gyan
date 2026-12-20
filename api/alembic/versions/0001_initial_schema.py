"""Initial schema: sessions, turns, turn_segments, reports, events.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SESSION_STATUS_CHECK = (
    "status IN ('draft', 'planned', 'consented', 'live', 'paused', "
    "'analyzing', 'ready', 'failed', 'abandoned')"
)
_TURN_ROLE_CHECK = "role IN ('interviewer', 'candidate')"


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_key_hash", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'draft'"),
            nullable=False,
        ),
        sa.Column("role_title", sa.Text(), nullable=True),
        sa.Column("resume_text", sa.Text(), nullable=True),
        sa.Column("jd_text", sa.Text(), nullable=True),
        sa.Column("jd_sha256", sa.Text(), nullable=True),
        sa.Column("prefs", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("keyterms", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("consent", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "connection_epoch",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("cursor", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("echo_mode", sa.Text(), nullable=True),
        sa.Column(
            "active_seconds",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_SESSION_STATUS_CHECK, name=op.f("ck_sessions_status")),
        sa.PrimaryKeyConstraint("id", name="pk_sessions"),
    )
    op.create_index("ix_sessions_owner_key_hash", "sessions", ["owner_key_hash"], unique=False)

    op.create_table(
        "turns",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("spoken_text", sa.Text(), nullable=True),
        sa.Column(
            "interrupted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("delivery_state", sa.Text(), nullable=True),
        sa.Column("topic_id", sa.Text(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("segment_ids", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("audio_ms", sa.Integer(), nullable=True),
        sa.Column("latency", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(_TURN_ROLE_CHECK, name=op.f("ck_turns_role")),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name="fk_turns_session_id_sessions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("session_id", "seq", name="pk_turns"),
    )

    op.create_table(
        "turn_segments",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("turn_seq", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id", "turn_seq"],
            ["turns.session_id", "turns.seq"],
            name="fk_turn_segments_turn",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("session_id", "segment_id", name="pk_turn_segments"),
    )
    op.create_index(
        "ix_turn_segments_session_turn",
        "turn_segments",
        ["session_id", "turn_seq"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION sync_turn_segments() RETURNS TRIGGER AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                DELETE FROM turn_segments
                WHERE session_id = OLD.session_id AND turn_seq = OLD.seq;
            END IF;

            IF NEW.segment_ids IS NOT NULL THEN
                INSERT INTO turn_segments (session_id, segment_id, turn_seq)
                SELECT NEW.session_id, seg_id, NEW.seq
                FROM unnest(NEW.segment_ids) AS seg_id
                WHERE seg_id IS NOT NULL;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_turns_sync_segments
        AFTER INSERT OR UPDATE OF segment_ids ON turns
        FOR EACH ROW
        EXECUTE FUNCTION sync_turn_segments();
        """
    )

    op.create_table(
        "reports",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("input_last_seq", sa.Integer(), nullable=True),
        sa.Column("rubric_version", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column(
            "attempt",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("verified_ratio", postgresql.REAL(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name="fk_reports_session_id_sessions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("session_id", name="pk_reports"),
    )

    op.create_table(
        "events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name="fk_events_session_id_sessions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_events"),
    )
    op.create_index("ix_events_session_id", "events", ["session_id"], unique=False)
    op.create_index("ix_events_type", "events", ["type"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_events_type", table_name="events")
    op.drop_index("ix_events_session_id", table_name="events")
    op.drop_table("events")

    op.drop_table("reports")

    op.execute("DROP TRIGGER IF EXISTS trg_turns_sync_segments ON turns;")
    op.execute("DROP FUNCTION IF EXISTS sync_turn_segments();")

    op.drop_index("ix_turn_segments_session_turn", table_name="turn_segments")
    op.drop_table("turn_segments")

    op.drop_table("turns")

    op.drop_index("ix_sessions_owner_key_hash", table_name="sessions")
    op.drop_table("sessions")
