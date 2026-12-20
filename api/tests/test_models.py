import importlib.util
from pathlib import Path

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models import Base, SessionStatus, TurnRole


def test_metadata_declares_core_tables_and_segment_uniqueness_side_table() -> None:
    assert set(Base.metadata.tables) == {
        "sessions",
        "turns",
        "turn_segments",
        "reports",
        "events",
        "daily_usage",
    }


def test_sessions_table_columns_constraints_and_indexes() -> None:
    table = Base.metadata.tables["sessions"]

    expected_columns = {
        "id",
        "owner_key_hash",
        "status",
        "role_title",
        "resume_text",
        "jd_text",
        "jd_sha256",
        "prefs",
        "plan",
        "keyterms",
        "consent",
        "connection_epoch",
        "cursor",
        "echo_mode",
        "active_seconds",
        "started_at",
        "ended_at",
        "end_reason",
        "created_at",
        "updated_at",
        "expires_at",
    }
    assert set(table.columns.keys()) == expected_columns
    assert [c.name for c in table.primary_key.columns] == ["id"]

    indexed_col_tuples = {tuple(c.name for c in idx.columns) for idx in table.indexes}
    assert ("owner_key_hash",) in indexed_col_tuples
    assert ("expires_at",) in indexed_col_tuples

    assert table.c.connection_epoch.server_default is not None
    assert table.c.active_seconds.server_default is not None

    check_sql = " ".join(
        str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint)
    )
    for status in SessionStatus:
        assert status.value in check_sql
    assert {s.value for s in SessionStatus} == {
        "draft",
        "planned",
        "consented",
        "live",
        "paused",
        "analyzing",
        "ready",
        "failed",
        "abandoned",
    }


def test_turns_and_turn_segments_schema_enforce_per_session_segment_uniqueness() -> None:
    turns = Base.metadata.tables["turns"]
    expected_turn_columns = {
        "session_id",
        "seq",
        "role",
        "text",
        "spoken_text",
        "interrupted",
        "delivery_state",
        "topic_id",
        "decision",
        "segment_ids",
        "audio_ms",
        "latency",
        "created_at",
    }
    assert set(turns.columns.keys()) == expected_turn_columns
    assert [c.name for c in turns.primary_key.columns] == ["session_id", "seq"]
    assert turns.c.interrupted.server_default is not None

    turn_fks = list(turns.foreign_keys)
    assert len(turn_fks) == 1
    assert turn_fks[0].target_fullname == "sessions.id"
    assert turn_fks[0].ondelete == "CASCADE"

    check_sql = " ".join(
        str(c.sqltext) for c in turns.constraints if isinstance(c, CheckConstraint)
    )
    for role in TurnRole:
        assert role.value in check_sql
    assert {r.value for r in TurnRole} == {"interviewer", "candidate"}

    segments = Base.metadata.tables["turn_segments"]
    assert set(segments.columns.keys()) == {"session_id", "segment_id", "turn_seq"}
    assert [c.name for c in segments.primary_key.columns] == ["session_id", "segment_id"]
    fk_constraints = list(segments.foreign_key_constraints)
    assert len(fk_constraints) == 1
    assert fk_constraints[0].ondelete == "CASCADE"
    assert [e.target_fullname for e in fk_constraints[0].elements] == [
        "turns.session_id",
        "turns.seq",
    ]


def test_reports_table_columns_and_cascade_fk() -> None:
    reports = Base.metadata.tables["reports"]
    expected_columns = {
        "session_id",
        "status",
        "input_last_seq",
        "rubric_version",
        "prompt_version",
        "attempt",
        "lease_until",
        "model",
        "result",
        "verified_ratio",
        "error",
        "created_at",
        "updated_at",
    }
    assert set(reports.columns.keys()) == expected_columns
    assert [c.name for c in reports.primary_key.columns] == ["session_id"]

    fks = list(reports.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "sessions.id"
    assert fks[0].ondelete == "CASCADE"


def test_events_table_columns_nullable_cascade_fk_and_no_transcript_columns() -> None:
    events = Base.metadata.tables["events"]
    assert set(events.columns.keys()) == {"id", "session_id", "type", "payload", "at", "env"}
    assert [c.name for c in events.primary_key.columns] == ["id"]
    assert events.c.session_id.nullable is True
    assert events.c.at.server_default is not None
    assert events.c.env.nullable is False
    assert events.c.env.server_default is not None

    fks = list(events.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "sessions.id"
    assert fks[0].ondelete == "CASCADE"


def test_daily_usage_table_columns_and_composite_pk() -> None:
    usage = Base.metadata.tables["daily_usage"]
    assert set(usage.columns.keys()) == {"day", "provider", "requests", "tokens", "units"}
    assert [c.name for c in usage.primary_key.columns] == ["day", "provider"]
    for col in ("requests", "tokens", "units"):
        assert usage.c[col].nullable is False
        assert usage.c[col].server_default is not None


def test_migrations_ddl_constraint_names_match_orm_metadata() -> None:
    versions_dir = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    migration_paths = [
        versions_dir / "0001_initial_schema.py",
        versions_dir / "0002_usage_expiry_env.py",
    ]

    rendered_sql: list[str] = []

    ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "target_metadata": Base.metadata,
            "output_buffer": None,
        },
    )
    ctx._proxy = None  # ensure clean offline proxy
    ctx.impl.output_buffer = type(
        "_Buf",
        (),
        {"write": lambda self, text: rendered_sql.append(text), "flush": lambda self: None},
    )()

    with Operations.context(ctx):
        for idx_num, migration_path in enumerate(migration_paths, start=1):
            spec = importlib.util.spec_from_file_location(f"migration_000{idx_num}", migration_path)
            assert spec is not None and spec.loader is not None
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            migration.upgrade()

    migration_ddl = "\n".join(rendered_sql)
    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        model_ddl = str(CreateTable(table).compile(dialect=dialect))
        for constraint in table.constraints:
            if constraint.name:
                assert f"CONSTRAINT {constraint.name} " in model_ddl
                assert f"CONSTRAINT {constraint.name} " in migration_ddl
        for index in table.indexes:
            assert index.name is not None
            assert str(CreateIndex(index).compile(dialect=dialect)) in migration_ddl
    assert "ck_sessions_ck_sessions_status" not in migration_ddl
    assert "ck_turns_ck_turns_role" not in migration_ddl
