from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.interview import isolated_parse
from app.interview.documents import (
    DocumentTooLargeError,
    ExtractionCancelledError,
    InvalidDocumentError,
    ScannedDocumentError,
    extract_text,
)
from app.interview.isolated_parse import IsolatedParser

SAMPLE_PDF = Path(__file__).resolve().parents[3] / "samples" / "sample-resume.pdf"


@pytest.fixture
def misbehaving() -> Iterator[IsolatedParser]:
    parser = IsolatedParser(target="tests.interview.parse_targets:misbehave")
    try:
        yield parser
    finally:
        parser.close()


def test_a_resume_read_in_the_child_matches_reading_it_here(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.interview.isolated_parse")
    parser = IsolatedParser()
    try:
        data = SAMPLE_PDF.read_bytes()
        assert parser.extract(data, "sample-resume.pdf") == extract_text(data, "sample-resume.pdf")
    finally:
        parser.close()
    # What the deploy check reads in the Render log.
    assert "Résumé parser process ready in" in caplog.text
    assert "killed first on out-of-memory:" in caplog.text


def test_a_stopped_parse_kills_the_child_and_the_next_file_still_reads(
    misbehaving: IsolatedParser,
) -> None:
    assert misbehaving.extract(b"x", "ok.pdf").text == "read in a child process"
    first_child = misbehaving._process
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(ExtractionCancelledError):
        misbehaving.extract(b"x", "hang.pdf", cancel)
    assert time.monotonic() - started < 5.0
    assert first_child is not None and not first_child.is_alive()
    assert misbehaving.extract(b"x", "ok.pdf").text == "read in a child process"


def test_a_child_that_dies_mid_parse_reports_the_file_as_too_complex(
    misbehaving: IsolatedParser, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(DocumentTooLargeError):
        misbehaving.extract(b"x", "die.pdf")
    assert "exit code 3" in caplog.text
    assert misbehaving.extract(b"x", "ok.pdf").text == "read in a child process"


def test_a_child_that_ran_out_of_memory_is_replaced(misbehaving: IsolatedParser) -> None:
    misbehaving.extract(b"x", "ok.pdf")
    first_child = misbehaving._process
    with pytest.raises(DocumentTooLargeError):
        misbehaving.extract(b"x", "oom.pdf")
    assert misbehaving._process is not first_child
    assert misbehaving.extract(b"x", "ok.pdf").text == "read in a child process"


def test_giving_up_while_the_child_is_still_starting_is_prompt_and_keeps_it() -> None:
    parser = IsolatedParser(target="tests.interview.slow_import_target:extract")
    try:
        parser.start()
        child = parser._process
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        started = time.monotonic()
        with pytest.raises(ExtractionCancelledError):
            parser.extract(b"x" * 3_000_000, "big.pdf", cancel)
        assert time.monotonic() - started < 1.5
        assert parser._process is child and child is not None and child.is_alive()
        assert parser.extract(b"x", "ok.pdf").text == "read after a slow start"
    finally:
        parser.close()


def test_the_memory_cap_leaves_room_in_the_container(tmp_path: Path) -> None:
    mib = 1024 * 1024

    def headroom(current_mib: int, limit: str = str(512 * mib)) -> int:
        (tmp_path / "memory.max").write_text(limit)
        (tmp_path / "memory.current").write_text(str(current_mib * mib))
        return isolated_parse.memory_headroom_bytes(160 * mib, cgroup_root=tmp_path)

    assert headroom(200) == 160 * mib  # plenty free: the default
    assert headroom(300) == (512 - 300 - 64) * mib  # what's free, less a reserve
    assert headroom(490) == 32 * mib  # nearly full: a small floor
    assert headroom(490, limit="max") == 160 * mib  # no container limit
    assert isolated_parse.memory_headroom_bytes(160 * mib, cgroup_root=tmp_path / "x") == (
        160 * mib
    )


async def test_the_api_still_starts_when_the_parser_process_cannot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import create_app
    from tests.services._db_helpers import make_test_settings

    def cannot_spawn(self: IsolatedParser) -> None:
        raise OSError("fork failed")

    monkeypatch.setattr(IsolatedParser, "start", cannot_spawn)
    monkeypatch.setattr("app.main._preimport_heavy_modules", lambda: None)
    app = create_app(
        make_test_settings(resume_parse_isolated=True), preimport=True, enable_purge_loop=False
    )
    async with app.router.lifespan_context(app):
        assert app.state.resume_parser is not None


def test_the_pypdf_hooks_are_installed() -> None:
    from app.interview import documents

    assert documents.PYPDF_HOOKS_INSTALLED


def test_errors_keep_their_kind_but_unexpected_ones_lose_their_message(
    misbehaving: IsolatedParser,
) -> None:
    with pytest.raises(ScannedDocumentError, match="Too little readable text"):
        misbehaving.extract(b"x", "scanned.pdf")
    with pytest.raises(InvalidDocumentError) as unexpected:
        misbehaving.extract(b"x", "boom.pdf")
    assert "secret" not in str(unexpected.value)
