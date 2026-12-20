"""Contract tests for /ws/interview/{session_id} (Origin, auth timeout, close codes, duplex)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import struct
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.core.protocol import (
    CLOSE_AUTH,
    CLOSE_CAPACITY,
    CLOSE_NOT_FOUND,
    CLOSE_NOT_LIVE,
    CLOSE_SUPERSEDED,
    DOWNLINK_HEADER_BYTES,
    UPLINK_FRAME_BYTES,
)
from app.routes.ws import router
from app.runtime.memory import (
    InMemoryAdmission,
    InMemoryJournal,
    InMemoryQuotaLedger,
    InMemoryReportJobs,
)
from app.services.journal import SessionAuthError, SessionNotFoundError
from app.services.quota import reserve_excluded
from tests.runtime.fakes import (
    ManualClock,
    ScriptedLlm,
    ScriptedStt,
    ScriptedTts,
    make_test_snapshot,
)


def _make_interview_app(
    *,
    max_live_sessions: int = 1,
    allowed_origins: list[str] | None = None,
    auth_timeout_s: float | None = None,
    llm_scripts: list[Any] | None = None,
) -> tuple[
    FastAPI,
    InMemoryJournal,
    InMemoryAdmission,
    InMemoryReportJobs,
    list[ScriptedStt],
    list[ScriptedTts],
]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="development",
        gnani_api_key=SecretStr("fake-gnani-key"),
        groq_api_key=SecretStr("fake-groq-key"),
        allowed_origins=allowed_origins or ["http://localhost:3000"],
        max_live_sessions=max_live_sessions,
    )
    app = FastAPI()
    app.state.settings = settings
    journal = InMemoryJournal()
    ledger = InMemoryQuotaLedger()
    admission = InMemoryAdmission(max_live_sessions=max_live_sessions)
    report_jobs = InMemoryReportJobs()

    app.state.journal = journal
    app.state.ledger = ledger
    app.state.admission = admission
    app.state.report_jobs = report_jobs
    if auth_timeout_s is not None:
        app.state.ws_auth_timeout_s = auth_timeout_s

    stts: list[ScriptedStt] = []
    ttss: list[ScriptedTts] = []
    llms: list[ScriptedLlm] = []
    clock = ManualClock()

    def stt_factory(**kwargs: Any) -> ScriptedStt:
        inst = ScriptedStt(kwargs["on_event"], clock)
        stts.append(inst)
        return inst

    def tts_factory(**kwargs: Any) -> ScriptedTts:
        inst = ScriptedTts(chunk_ms=100)
        ttss.append(inst)
        return inst

    def llm_factory(**kwargs: Any) -> ScriptedLlm:
        inst = ScriptedLlm(scripts=llm_scripts)
        llms.append(inst)
        return inst

    app.state.stt_factory = stt_factory
    app.state.tts_factory = tts_factory
    app.state.llm_factory = llm_factory
    app.state._test_llms = llms
    app.include_router(router)
    return app, journal, admission, report_jobs, stts, ttss


def test_ws_interview_rejects_disallowed_or_missing_origin() -> None:
    app, journal, _, _, _, _ = _make_interview_app()
    snap = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000001")
    snap.status = "consented"
    journal.seed(snap, owner_key="k1")
    client = TestClient(app)

    with (
        pytest.raises(WebSocketDisconnect) as exc_bad,
        client.websocket_connect(
            "/ws/interview/00000000-0000-4000-8000-000000000001",
            headers={"Origin": "https://evil.example.invalid"},
        ),
    ):
        pass
    assert exc_bad.value.code == CLOSE_AUTH

    with (
        pytest.raises(WebSocketDisconnect) as exc_missing,
        client.websocket_connect("/ws/interview/00000000-0000-4000-8000-000000000001"),
    ):
        pass
    assert exc_missing.value.code == CLOSE_AUTH


def test_ws_interview_closes_4401_on_auth_timeout_or_wrong_first_frame() -> None:
    app, journal, _, _, _, _ = _make_interview_app(auth_timeout_s=0.05)
    snap = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000002")
    snap.status = "consented"
    journal.seed(snap, owner_key="k1")
    client = TestClient(app)

    # Wrong first frame -> 4401
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000002",
        headers={"Origin": "http://localhost:3000"},
    ) as ws:
        ws.send_json({"t": "ping", "at_ms": 1})
        with pytest.raises(WebSocketDisconnect) as exc_wrong:
            ws.receive_json()
        assert exc_wrong.value.code == CLOSE_AUTH

    # No auth frame within timeout -> 4401
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000002",
        headers={"Origin": "http://localhost:3000"},
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as exc_to:
            ws.receive_json()
        assert exc_to.value.code == CLOSE_AUTH


def test_ws_interview_maps_attach_errors_to_4404_4401_4409_and_capacity_4429() -> None:
    app, journal, admission, _, _, _ = _make_interview_app(max_live_sessions=1)

    snap_ok = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000003")
    snap_ok.status = "consented"
    journal.seed(snap_ok, owner_key="good-key", recording_consent=True)

    snap_no_consent = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000004")
    snap_no_consent.status = "consented"
    journal.seed(snap_no_consent, owner_key="good-key", recording_consent=False)

    snap_done = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000005")
    snap_done.status = "ready"
    journal.seed(snap_done, owner_key="good-key", recording_consent=True)

    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}

    # Missing session -> 4404
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-0000000000ff", headers=origin
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "good-key", "mode": "start", "echo_mode": "headset"}
        )
        with pytest.raises(WebSocketDisconnect) as exc_404:
            ws.receive_json()
        assert exc_404.value.code == CLOSE_NOT_FOUND

    # Wrong owner key -> 4401
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000003", headers=origin
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "wrong-key", "mode": "start", "echo_mode": "headset"}
        )
        with pytest.raises(WebSocketDisconnect) as exc_401:
            ws.receive_json()
        assert exc_401.value.code == CLOSE_AUTH

    # Missing recording consent -> 4401
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000004", headers=origin
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "good-key", "mode": "start", "echo_mode": "headset"}
        )
        with pytest.raises(WebSocketDisconnect) as exc_consent:
            ws.receive_json()
        assert exc_consent.value.code == CLOSE_AUTH

    # Non-attachable status -> 4409
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000005", headers=origin
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "good-key", "mode": "start", "echo_mode": "headset"}
        )
        with pytest.raises(WebSocketDisconnect) as exc_409:
            ws.receive_json()
        assert exc_409.value.code == CLOSE_NOT_LIVE

    # Capacity exhausted -> 4429 before attach (row stays consented, epoch untouched)
    before_429 = journal.get_stored("00000000-0000-4000-8000-000000000003")
    assert before_429 is not None
    assert admission.acquire("other-busy-session") is True
    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000003", headers=origin
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "good-key", "mode": "start", "echo_mode": "headset"}
        )
        with pytest.raises(WebSocketDisconnect) as exc_429:
            ws.receive_json()
        assert exc_429.value.code == CLOSE_CAPACITY
    after_429 = journal.get_stored("00000000-0000-4000-8000-000000000003")
    assert after_429 is not None
    assert after_429.status == "consented"
    assert after_429.epoch == before_429.epoch
    admission.release("other-busy-session")
    assert admission.active_count == 0


def test_ws_interview_closes_4404_or_4401_when_admission_refuses_the_id_or_owner() -> None:
    app, journal, _, _, _, _ = _make_interview_app()

    class OwnerCheckingAdmission:
        """Follows SessionAdmission: unknown ids and other owners' keys raise before capacity."""

        active_count = 0

        async def acquire(self, session_id: str, owner_key_hash: str) -> bool:
            if session_id.endswith("ff"):
                raise SessionNotFoundError("Session not found.")
            raise SessionAuthError("Owner key mismatch.")

        def release(self, session_id: str) -> None:
            return None

    app.state.admission = OwnerCheckingAdmission()
    snap = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000003")
    snap.status = "consented"
    journal.seed(snap, owner_key="good-key")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}
    auth = {"t": "auth", "owner_key": "wrong-key", "mode": "start", "echo_mode": "headset"}

    for sid, expected in (
        ("00000000-0000-4000-8000-0000000000ff", CLOSE_NOT_FOUND),
        ("00000000-0000-4000-8000-000000000003", CLOSE_AUTH),
    ):
        with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws:
            ws.send_json(auth)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == expected
    stored = journal.get_stored("00000000-0000-4000-8000-000000000003")
    assert stored is not None and stored.status == "consented" and stored.epoch == snap.epoch


def test_ws_interview_refuses_oversized_or_deeply_nested_text_frames() -> None:
    app, journal, _, _, _, _ = _make_interview_app()
    sid = "00000000-0000-4000-8000-0000000000b1"
    snap = make_test_snapshot(session_id=sid, epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}
    auth = {"t": "auth", "owner_key": "owner-secret", "mode": "start", "echo_mode": "headset"}
    nested = "[" * 3000 + "]" * 3000

    for bad_auth in (
        json.dumps({**auth, "pad": "x" * 20_000}),
        json.dumps(auth)[:-1] + ', "pad": ' + nested + "}",
    ):
        with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws:
            ws.send_text(bad_auth)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == CLOSE_AUTH

    with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws:
        ws.send_json(auth)
        assert ws.receive_json()["t"] == "ready"
        ws.send_text(json.dumps({"t": "ping", "at_ms": 1, "pad": "x" * 20_000}))
        ws.send_text('{"t": "ping", "at_ms": 2, "pad": ' + nested + "}")
        ws.send_json({"t": "ping", "at_ms": 3})
        pongs: list[Any] = []
        for _ in range(60):
            msg = ws.receive()
            if msg.get("text") and json.loads(msg["text"]).get("t") == "pong":
                pongs.append(json.loads(msg["text"])["at_ms"])
                break
        assert pongs == [3]


def test_ws_interview_runs_full_turn_ping_pong_and_releases_admission_on_end() -> None:
    app, journal, admission, report_jobs, stts, _ = _make_interview_app(
        llm_scripts=[["[PROBE:result] ", "How did you verify that the retry queue held up?"]]
    )
    snap = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000006", epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)

    def drain_until_audio(ws: Any, target_gen: int) -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []
        audio_count = 0
        for _ in range(40):
            msg = ws.receive()
            if msg.get("bytes") is not None:
                gen, _ = struct.unpack("<II", msg["bytes"][:DOWNLINK_HEADER_BYTES])
                if gen == target_gen:
                    audio_count += 1
                    if audio_count >= 2:
                        return seen
            elif msg.get("text") is not None:
                import json

                seen.append(json.loads(msg["text"]))
        raise AssertionError(f"Did not receive audio for gen={target_gen}; seen={seen}")

    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000006",
        headers={"Origin": "http://localhost:3000"},
    ) as ws:
        ws.send_json(
            {"t": "auth", "owner_key": "owner-secret", "mode": "start", "echo_mode": "headset"}
        )
        ready = ws.receive_json()
        assert ready == {
            "t": "ready",
            "session_id": "00000000-0000-4000-8000-000000000006",
            "epoch": 1,
            "resumed": False,
        }
        assert admission.active_count == 1

        # Ping/pong works while live.
        ws.send_json({"t": "ping", "at_ms": 42})
        # Binary uplink frame reaches STT.
        ws.send_bytes(b"\x01\x00" * (UPLINK_FRAME_BYTES // 2))

        # Unified greeting + Topic 1 opening (gen 1, 2 clauses = 4 chunks) -> playback done.
        msgs1 = drain_until_audio(ws, target_gen=1)
        msgs1b = drain_until_audio(ws, target_gen=1)
        ws.send_json({"t": "playback", "gen": 1, "event": "done", "played_ms": 400})

        # Send typed answer -> receives gen 2 reply audio + turn_metrics!
        ws.send_json({"t": "text_answer", "text": "I rebuilt the Kafka consumer with batching."})
        msgs2 = drain_until_audio(ws, target_gen=2)
        assert any(m.get("t") == "pong" and m.get("at_ms") == 42 for m in msgs1 + msgs1b + msgs2)
        assert any(m.get("t") == "turn_saved" for m in msgs2)
        assert any(m.get("t") == "turn_metrics" for m in msgs2)
        ws.send_json({"t": "playback", "gen": 2, "event": "done", "played_ms": 200})

        # Candidate ends interview -> closing audio (gen 3) -> ended message!
        ws.send_json({"t": "end"})
        drain_until_audio(ws, target_gen=3)
        ws.send_json({"t": "playback", "gen": 3, "event": "done", "played_ms": 200})

        ended_msg = None
        for _ in range(20):
            msg = ws.receive()
            if msg.get("text"):
                import json

                parsed = json.loads(msg["text"])
                if parsed.get("t") == "ended":
                    ended_msg = parsed
                    break
        assert ended_msg is not None
        assert ended_msg["reason"] == "candidate_ended"
        assert ended_msg["report_path"] == "/s/00000000-0000-4000-8000-000000000006/report"

    # Admission MUST be released, report job enqueued, and STT closed!
    assert admission.active_count == 0
    assert report_jobs.enqueued == ["00000000-0000-4000-8000-000000000006"]
    assert len(stts) == 1 and stts[0].closed is True
    assert len(stts[0].frames) >= 1
    assert len(app.state._test_llms) == 1 and app.state._test_llms[0].prewarmed is True


def test_ws_interview_second_connection_supersedes_first_with_4001() -> None:
    app, journal, admission, _, _, _ = _make_interview_app(max_live_sessions=1)
    snap = make_test_snapshot(session_id="00000000-0000-4000-8000-000000000007", epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}

    with client.websocket_connect(
        "/ws/interview/00000000-0000-4000-8000-000000000007", headers=origin
    ) as ws1:
        ws1.send_json(
            {"t": "auth", "owner_key": "owner-secret", "mode": "start", "echo_mode": "headset"}
        )
        r1 = ws1.receive_json()
        assert r1["t"] == "ready" and r1["epoch"] == 1

        with client.websocket_connect(
            "/ws/interview/00000000-0000-4000-8000-000000000007", headers=origin
        ) as ws2:
            ws2.send_json(
                {"t": "auth", "owner_key": "owner-secret", "mode": "resume", "echo_mode": "headset"}
            )
            r2 = ws2.receive_json()
            assert r2["t"] == "ready" and r2["epoch"] == 2 and r2["resumed"] is True
            # Admission slot MUST still be held by ws2 even after ws1 gets closed!
            assert admission.active_count == 1

            # ws1 receives close code 4001!
            closed_code = None
            for _ in range(30):
                try:
                    msg = ws1.receive()
                    if msg.get("type") == "websocket.close":
                        closed_code = msg.get("code")
                        break
                except WebSocketDisconnect as exc:
                    closed_code = exc.code
                    break
            assert closed_code == CLOSE_SUPERSEDED

    assert admission.active_count == 0


def test_a_takeover_keeps_the_older_connections_unsaved_llm_calls_and_time() -> None:
    from app.routes import ws as ws_routes

    app, journal, _, _, _, _ = _make_interview_app(max_live_sessions=1)
    sid = "00000000-0000-4000-8000-000000000017"
    snap = make_test_snapshot(session_id=sid, epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}
    auth = {"t": "auth", "owner_key": "owner-secret", "echo_mode": "headset"}

    with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws1:
        ws1.send_json({**auth, "mode": "start"})
        assert ws1.receive_json()["t"] == "ready"
        first = ws_routes._ACTIVE_CONNECTIONS[sid].runtime
        assert first is not None
        # Spent since the last cursor save; a takeover must not hand them back.
        first._llm_calls = 7
        first._active_elapsed_s = 300.0

        with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws2:
            ws2.send_json({**auth, "mode": "resume"})
            assert ws2.receive_json()["t"] == "ready"
            second = ws_routes._ACTIVE_CONNECTIONS[sid].runtime
            assert second is not None and second is not first
            calls, elapsed = second.spent
            assert calls == 7
            assert elapsed >= 300.0


def test_a_takeover_of_a_connection_still_starting_keeps_what_it_inherited() -> None:
    from app.routes import ws as ws_routes

    app, journal, _, _, _, _ = _make_interview_app(max_live_sessions=1)
    sid = "00000000-0000-4000-8000-000000000018"
    snap = make_test_snapshot(session_id=sid, epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}
    auth = {"t": "auth", "owner_key": "owner-secret", "echo_mode": "headset"}

    with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws1:
        ws1.send_json({**auth, "mode": "start"})
        assert ws1.receive_json()["t"] == "ready"
        # As if a second socket had inherited this much and was superseded before its
        # runtime existed.
        starting = ws_routes._ACTIVE_CONNECTIONS[sid]
        starting.runtime = None
        starting.spent_floor = (7, 300.0)

        with client.websocket_connect(f"/ws/interview/{sid}", headers=origin) as ws2:
            ws2.send_json({**auth, "mode": "resume"})
            assert ws2.receive_json()["t"] == "ready"
            third = ws_routes._ACTIVE_CONNECTIONS[sid].runtime
            assert third is not None
            calls, elapsed = third.spent
            assert calls == 7
            assert elapsed >= 300.0


def test_ws_interview_only_admits_canonical_session_ids_with_the_owner_key_hash() -> None:
    app, journal, admission, _, _, _ = _make_interview_app()
    acquire_calls: list[tuple[str, ...]] = []
    real_acquire = admission.acquire

    def recording_acquire(*args: str) -> bool:
        acquire_calls.append(args)
        return real_acquire(*args)

    admission.acquire = recording_acquire  # type: ignore[method-assign]
    canonical = "0a1b2c3d-0000-4000-8000-00000000abcd"
    snap = make_test_snapshot(session_id=canonical, epoch=0)
    snap.status = "consented"
    journal.seed(snap, owner_key="owner-secret")
    client = TestClient(app)
    origin = {"Origin": "http://localhost:3000"}
    auth = {"t": "auth", "owner_key": "owner-secret", "mode": "start", "echo_mode": "headset"}

    for bad_id in ("not-a-uuid", "0a1b2c3d-0000-4000-8000"):
        with client.websocket_connect(f"/ws/interview/{bad_id}", headers=origin) as ws:
            ws.send_json(auth)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == CLOSE_NOT_FOUND
    assert acquire_calls == []

    with client.websocket_connect(f"/ws/interview/{canonical.upper()}", headers=origin) as ws:
        ws.send_json(auth)
        ready = ws.receive_json()
        assert ready["t"] == "ready" and ready["session_id"] == canonical
    assert acquire_calls == [(canonical, hashlib.sha256(b"owner-secret").hexdigest())]
    assert admission.active_count == 0


def test_ws_interview_llm_calls_spare_the_demo_reserve_unless_it_is_the_sample() -> None:
    def reserve_flag_seen_by_llm(plan_source: str) -> list[bool]:
        app, journal, _, _, _, _ = _make_interview_app()
        flags: list[bool] = []

        class FlagRecordingLlm(ScriptedLlm):
            async def stream_reply(
                self, messages: list[dict[str, str]], *, max_tokens: int = 150
            ) -> AsyncIterator[str]:
                flags.append(reserve_excluded.get())
                async for piece in super().stream_reply(messages, max_tokens=max_tokens):
                    yield piece

        app.state.llm_factory = lambda **_: FlagRecordingLlm()
        sid = "00000000-0000-4000-8000-0000000000a1"
        snap = make_test_snapshot(session_id=sid, epoch=0)
        snap.status = "consented"
        snap.plan = snap.plan.model_copy(update={"source": plan_source})
        journal.seed(snap, owner_key="owner-secret")
        with TestClient(app).websocket_connect(
            f"/ws/interview/{sid}", headers={"Origin": "http://localhost:3000"}
        ) as ws:
            ws.send_json(
                {"t": "auth", "owner_key": "owner-secret", "mode": "start", "echo_mode": "headset"}
            )
            assert ws.receive_json()["t"] == "ready"
            ws.send_json({"t": "text_answer", "text": "I rebuilt the Kafka consumer."})
            for _ in range(80):
                if flags:
                    break
                ws.receive()
        return flags

    assert reserve_flag_seen_by_llm("llm")[:1] == [True]
    assert reserve_flag_seen_by_llm("sample")[:1] == [False]


def test_ws_interview_caps_unauthenticated_sockets_per_ip_and_per_process() -> None:
    app, _, _, _, _, _ = _make_interview_app(auth_timeout_s=10.0)
    client = TestClient(app)
    path = "/ws/interview/00000000-0000-4000-8000-000000000001"

    def connect(ip: str) -> Any:
        return client.websocket_connect(
            path, headers={"Origin": "http://localhost:3000", "CF-Connecting-IP": ip}
        )

    def assert_rejected_with_capacity(ip: str) -> None:
        with connect(ip) as ws, pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == CLOSE_CAPACITY

    with contextlib.ExitStack() as stack:
        for _ in range(3):
            stack.enter_context(connect("198.51.100.7"))
        with connect("198.51.100.7"):
            assert_rejected_with_capacity("198.51.100.7")
        # The socket that stopped waiting freed its slot, and only that one.
        stack.enter_context(connect("198.51.100.7"))
        assert_rejected_with_capacity("198.51.100.7")
        # Another caller is unaffected by one IP's waiting sockets.
        stack.enter_context(connect("198.51.100.8"))

    with contextlib.ExitStack() as stack:
        for i in range(20):
            stack.enter_context(connect(f"203.0.113.{i + 1}"))
        assert_rejected_with_capacity("203.0.113.200")
