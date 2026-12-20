"""Reads résumé files in a child process.

A crafted PDF or DOCX that exhausts memory or CPU inside pypdf or python-docx then takes
down only that process, never the API serving live interviews.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import threading
import time
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from typing import cast

from app.interview.documents import (
    DocumentError,
    DocumentTooLargeError,
    ExtractionCancelledError,
    ExtractResult,
    InvalidDocumentError,
    ScannedDocumentError,
)
from app.interview.parse_child import TOO_COMPLEX, memory_headroom_bytes, serve

__all__ = ["IsolatedParser", "memory_headroom_bytes"]

logger = logging.getLogger(__name__)

DEFAULT_TARGET = "app.interview.documents:extract_text"
_MIB = 1024 * 1024
# Memory the child may add once its imports are done (Linux only), never more than the
# container has free less a reserve for the API process.
CHILD_MEMORY_HEADROOM_BYTES = 160 * _MIB
STARTUP_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 0.05
_ERRORS: dict[str, type[DocumentError]] = {
    cls.__name__: cls for cls in (InvalidDocumentError, DocumentTooLargeError, ScannedDocumentError)
}


class IsolatedParser:
    """One child process, reused across files and replaced after a crash or a stop."""

    def __init__(
        self,
        *,
        target: str = DEFAULT_TARGET,
        memory_headroom_bytes: int = CHILD_MEMORY_HEADROOM_BYTES,
    ) -> None:
        self._target = target
        self._headroom = memory_headroom_bytes
        self._lock = threading.Lock()
        self._process: BaseProcess | None = None
        self._conn: Connection | None = None
        self._ready = False

    def start(self) -> None:
        """Start the child now, so the first upload doesn't wait for its imports."""
        with self._lock:
            self._ensure_started()

    def close(self) -> None:
        with self._lock:
            self._stop()

    def extract(
        self, data: bytes, filename: str, cancel: threading.Event | None = None
    ) -> ExtractResult:
        with self._lock:
            conn, process = self._ensure_started()
            try:
                self._wait_until_ready(conn, process, cancel)
                conn.send((data, filename))
                while not conn.poll(POLL_INTERVAL_S):
                    if cancel is not None and cancel.is_set():
                        self._restart()
                        raise ExtractionCancelledError("Document parsing was stopped.")
                    if not process.is_alive():
                        raise EOFError
                reply = conn.recv()
            except (EOFError, OSError):
                # The child died: most likely its memory cap or the kernel's OOM killer.
                self._restart(died=True)
                raise DocumentTooLargeError(TOO_COMPLEX) from None
            if reply[0] == "out_of_memory":
                self._restart()
                raise DocumentTooLargeError(TOO_COMPLEX)
        status, *rest = reply
        if status == "ok":
            text, pages, kind, warnings = rest
            return ExtractResult(text=text, pages=pages, kind=kind, warnings=warnings)
        name, message = rest
        raise _ERRORS.get(name, InvalidDocumentError)(message)

    def _wait_until_ready(
        self, conn: Connection, process: BaseProcess, cancel: threading.Event | None
    ) -> None:
        """Wait for a new child's imports. Giving up here keeps the child: it is still useful."""
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not self._ready:
            if conn.poll(POLL_INTERVAL_S):
                _, import_s, memory_cap, oom_first = conn.recv()
                self._ready = True
                logger.info(
                    "Résumé parser process ready in %.1f s (memory cap %s, "
                    "killed first on out-of-memory: %s)",
                    import_s,
                    f"+{memory_cap // _MIB} MB" if memory_cap else "none",
                    "yes" if oom_first else "no",
                )
            elif cancel is not None and cancel.is_set():
                raise ExtractionCancelledError("Document parsing was stopped.")
            elif not process.is_alive():
                raise EOFError
            elif time.monotonic() > deadline:
                logger.warning("Résumé parser process did not start in time; replacing it")
                self._restart()
                raise ExtractionCancelledError("Document parsing was stopped.")

    def _ensure_started(self) -> tuple[Connection, BaseProcess]:
        if self._process is not None and self._conn is not None and self._process.is_alive():
            return self._conn, self._process
        self._stop(died=self._process is not None)
        context = multiprocessing.get_context("spawn")
        parent_conn, child_conn = context.Pipe()
        process = context.Process(
            target=serve,
            args=(child_conn, self._target, self._headroom),
            name="resume-parser",
            daemon=True,
        )
        process.start()
        child_conn.close()
        conn = cast(Connection, parent_conn)  # A PipeConnection on Windows; same API.
        self._process, self._conn, self._ready = process, conn, False
        return conn, process

    def _stop(self, *, died: bool = False) -> None:
        process, conn = self._process, self._conn
        self._process = self._conn = None
        self._ready = False
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()
        if process is not None:
            if died:
                process.join(timeout=2.0)
                logger.warning("Résumé parser process exited (exit code %s)", process.exitcode)
            if process.is_alive():
                process.kill()
            process.join(timeout=2.0)

    def _restart(self, *, died: bool = False) -> None:
        self._stop(died=died)
        self._ensure_started()  # Gets the next child's imports going now.
