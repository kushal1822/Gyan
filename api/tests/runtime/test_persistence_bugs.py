"""Regression tests reproducing Neon transcript/latency/greeting-gap persistence bugs."""

from __future__ import annotations

import asyncio

from app.assessment.metrics import compute_latency_summary
from app.runtime.actor import SessionRuntime
from app.runtime.memory import InMemoryReportJobs
from tests.runtime.fakes import (
    FakeClientSink,
    GatedJournal,
    ManualClock,
    ScriptedLlm,
    ScriptedStt,
    ScriptedTts,
    make_test_settings,
    make_test_snapshot,
)


def _create_runtime(
    *,
    llm: ScriptedLlm | None = None,
    tts: ScriptedTts | None = None,
    journal: GatedJournal | None = None,
    echo_mode: str = "speakers",
    settings_overrides: dict[str, object] | None = None,
) -> tuple[
    SessionRuntime,
    ManualClock,
    FakeClientSink,
    ScriptedStt,
    ScriptedTts,
    ScriptedLlm,
    GatedJournal,
    InMemoryReportJobs,
]:
    clock = ManualClock(start=0.0)
    sink = FakeClientSink()
    snap = make_test_snapshot()
    j = journal or GatedJournal()
    j.seed(snap, owner_key="owner-key")
    j._sessions[snap.id].snapshot.epoch = snap.epoch
    jobs = InMemoryReportJobs()
    fake_tts = tts or ScriptedTts(chunk_ms=500)
    fake_llm = llm or ScriptedLlm()
    settings = make_test_settings(**(settings_overrides or {}))

    runtime = SessionRuntime(
        snapshot=snap,
        settings=settings,
        mode="start",
        echo_mode=echo_mode,  # type: ignore[arg-type]
        client_send_json=sink.send_json,
        client_send_bytes=sink.send_bytes,
        client_close=sink.close,
        stt=None,
        tts=fake_tts,
        llm=fake_llm,
        journal=j,
        report_jobs=jobs,
        clock=clock,
        sleep=clock.sleep,
    )
    fake_stt = ScriptedStt(runtime.handle_stt_event, clock)
    runtime.attach_stt(fake_stt)
    return runtime, clock, sink, fake_stt, fake_tts, fake_llm, j, jobs


async def test_greeting_and_opening_play_as_one_gen_and_prevent_interstitial_candidate_turn() -> (
    None
):
    runtime, clock, sink, stt, tts, llm, journal, _ = _create_runtime(echo_mode="speakers")
    runtime.start()
    await clock.flush_loop(20)
    try:
        # Both greeting and Topic 1 opening MUST be synthesized under the SAME gen=1
        # (<=2 TTS calls).
        assert len(tts.calls) == 2
        assert tts.calls[0][0] == 1 and "Gyan" in tts.calls[0][1]
        assert tts.calls[1][0] == 1 and "Kafka pipeline" in tts.calls[1][1]
        assert len(llm.calls) == 0

        # Looping fake mic emits speech during greeting/opening before listening begins.
        stt.emit_transcript("Pre-opening mic bleed from fake wav.", segment_id="bleed-1")
        await clock.flush_loop(10)

        # Complete the unified gen=1 utterance.
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "started", "played_ms": 0}
        )
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "done", "played_ms": 2000}
        )
        await clock.flush_loop(15)

        assert runtime.state == "listening"
        stored = journal.get_stored("sess-1")
        assert stored is not None
        assert [t.role for t in stored.turns] == ["interviewer"]
        assert stored.cursor.asked_topic_ids == ["T1"]
        assert stored.cursor.coverage.get("R1") == "asked"
        # No premature LLM call triggered by pre-opening bleed!
        await clock.advance(2.5)
        assert len(llm.calls) == 0
    finally:
        await runtime.stop()


async def test_end_while_interviewer_speaking_persists_followup_and_open_candidate_turn() -> None:
    llm = ScriptedLlm(
        scripts=[
            ["[PROBE:mechanism] ", "How did you configure retry backoff on Kafka consumers?"],
        ]
    )
    runtime, clock, sink, stt, tts, _, journal, jobs = _create_runtime(
        llm=llm,
        echo_mode="speakers",
        settings_overrides={"llm_live_order": ["evon", "groq-qwen"]},
    )
    runtime.start()
    await clock.flush_loop(20)
    try:
        # Finish unified greeting+opening (gen 1).
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "done", "played_ms": 2000}
        )
        await clock.flush_loop(15)

        # Exchange 1: candidate answers -> Gyan starts speaking follow-up (gen 2),
        # playback NOT done yet!
        stt.emit_transcript("I rebuilt the Kafka consumer with batch writes.", segment_id="s-1")
        await clock.advance(1.7)
        await clock.flush_loop(20)
        assert runtime.state == "speaking"
        assert runtime.active_gen == 2
        runtime.handle_client_message(
            {"t": "playback", "gen": 2, "event": "started", "played_ms": 0}
        )

        # Candidate starts a 2nd answer (open turn, still in gate / during tail) and clicks End!
        stt.emit_transcript("We used exponential backoff up to thirty seconds.", segment_id="s-2")
        await clock.flush_loop(5)
        runtime.handle_client_message({"t": "end"})
        await clock.flush_loop(20)

        # Finish closing utterance.
        closing_gen = runtime.active_gen
        assert closing_gen is not None
        runtime.handle_client_message(
            {"t": "playback", "gen": closing_gen, "event": "done", "played_ms": 1000}
        )
        await clock.flush_loop(15)

        assert len(sink.messages_of("ended")) == 1
        assert jobs.enqueued == ["sess-1"]

        stored = journal.get_stored("sess-1")
        assert stored is not None
        assert stored.status == "analyzing"
        # ALL turns MUST be persisted: opening, cand #1, interviewer follow-up,
        # cand #2 (open->closed), closing!
        cand_texts = [t.text for t in stored.turns if t.role == "candidate"]
        int_texts = [t.text for t in stored.turns if t.role == "interviewer"]
        assert any("batch writes" in txt for txt in cand_texts)
        assert any("exponential backoff" in txt for txt in cand_texts)
        assert any("retry backoff" in txt for txt in int_texts)
    finally:
        await runtime.stop()


async def test_end_while_candidate_persist_inflight_still_persists_candidate_turn() -> None:
    journal = GatedJournal()
    llm = ScriptedLlm(scripts=[["[PROBE:result] ", "What was the measured throughput gain?"]])
    runtime, clock, sink, stt, _, _, _, jobs = _create_runtime(
        llm=llm,
        journal=journal,
        echo_mode="headset",
    )
    runtime.start()
    await clock.flush_loop(20)
    try:
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "done", "played_ms": 2000}
        )
        await clock.flush_loop(15)

        # Hold candidate turn upsert behind gate, send answer, then immediately click End!
        journal.persist_gate = asyncio.Event()
        runtime.handle_client_message(
            {"t": "text_answer", "text": "We cut settlement lag from 5 minutes to 22 seconds."}
        )
        await journal.persist_started.wait()

        runtime.handle_client_message({"t": "end"})
        await clock.flush_loop(5)
        journal.persist_gate.set()
        await clock.flush_loop(20)

        if runtime.active_gen is not None:
            runtime.handle_client_message(
                {"t": "playback", "gen": runtime.active_gen, "event": "done", "played_ms": 1000}
            )
            await clock.flush_loop(15)

        stored = journal.get_stored("sess-1")
        assert stored is not None
        assert any(t.role == "candidate" and "22 seconds" in t.text for t in stored.turns)
        assert jobs.enqueued == ["sess-1"]
    finally:
        await runtime.stop()


async def test_turn_latency_spans_and_client_metrics_persisted_for_report_metrics() -> None:
    llm = ScriptedLlm(scripts=[["[PROBE:result] ", "How did you verify consumer lag stayed low?"]])
    runtime, clock, sink, _, _, _, journal, _ = _create_runtime(llm=llm, echo_mode="headset")
    runtime.start()
    await clock.flush_loop(20)
    try:
        # Client sends greeting ear_to_ear_ms for seq=1 -> must NOT pollute reply latency summary.
        runtime.handle_client_message(
            {"t": "client_metrics", "seq": 1, "ear_to_ear_ms": 72.0, "stop_ms": None}
        )
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "done", "played_ms": 2000}
        )
        await clock.flush_loop(15)

        runtime.handle_client_message(
            {"t": "text_answer", "text": "We monitored lag in Prometheus."}
        )
        await clock.flush_loop(20)

        tm_msgs = sink.messages_of("turn_metrics")
        assert len(tm_msgs) == 1
        int_seq = tm_msgs[0]["seq"]

        # Browser sends client_metrics after playback finishes
        # (also test late arrival after upsert).
        runtime.handle_client_message(
            {"t": "playback", "gen": 2, "event": "done", "played_ms": 1000}
        )
        await clock.flush_loop(15)
        runtime.handle_client_message(
            {"t": "client_metrics", "seq": int_seq, "ear_to_ear_ms": 420.0, "stop_ms": None}
        )
        await clock.flush_loop(15)

        stored = journal.get_stored("sess-1")
        assert stored is not None
        opening_turn = next(t for t in stored.turns if t.seq == 1)
        assert (
            isinstance(opening_turn.latency, dict)
            and opening_turn.latency.get("provider") == "cached"
        )
        assert "ear_to_ear_ms" not in opening_turn.latency
        int_turn = next(t for t in stored.turns if t.seq == int_seq)
        assert int_turn.latency.get("provider") == "groq-qwen"
        assert int_turn.latency.get("server_total_ms") is not None
        assert int_turn.latency.get("ear_to_ear_ms") == 420.0

        summary = compute_latency_summary(stored.turns)
        assert summary["n"] == 1
        assert summary["p50_ms"] == 420.0
    finally:
        await runtime.stop()


async def test_cancelled_speculative_reply_does_not_create_seq_gaps() -> None:
    llm = ScriptedLlm(
        scripts=[
            ["[PROBE:result] ", "Premature speculative reply."],
            ["[PROBE:mechanism] ", "How did backoff isolate poison messages?"],
        ]
    )
    runtime, clock, sink, stt, _, _, journal, _ = _create_runtime(
        llm=llm,
        echo_mode="headset",
        settings_overrides={"llm_live_order": ["groq-qwen", "evon"]},
    )
    runtime.start()
    await clock.flush_loop(20)
    try:
        runtime.handle_client_message(
            {"t": "playback", "gen": 1, "event": "done", "played_ms": 2000}
        )
        await clock.flush_loop(15)

        # Segment 1 triggers speculative reply -> speech resumes -> speculative reply cancelled!
        stt.emit_transcript("I rebuilt the Kafka consumer service.", segment_id="g-1")
        await clock.advance(0.4)
        stt.emit_speech_start("u-2")
        await clock.flush_loop(5)

        # Segment 2 finishes turn -> real reply delivered!
        stt.emit_transcript("And added dead-letter retry queues.", segment_id="g-2")
        await clock.advance(1.7)
        await clock.flush_loop(20)
        assert runtime.active_gen is not None
        runtime.handle_client_message(
            {"t": "playback", "gen": runtime.active_gen, "event": "done", "played_ms": 1000}
        )
        await clock.flush_loop(15)

        stored = journal.get_stored("sess-1")
        assert stored is not None
        seqs = [t.seq for t in stored.turns]
        assert seqs == [1, 2, 3], f"Expected contiguous seqs [1, 2, 3], got {seqs}"
    finally:
        await runtime.stop()
