"""The résumé parser child process (see isolated_parse.py).

Standard library only, so on Linux the child lowers its CPU priority before it imports
pypdf and python-docx, and never competes with live interviews at the same priority.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import sys
import time
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

_MIB = 1024 * 1024
MIN_CHILD_MEMORY_HEADROOM_BYTES = 32 * _MIB
CONTAINER_MEMORY_RESERVE_BYTES = 64 * _MIB
# A parse that leaves the child this much bigger ends it; the next upload gets a fresh one.
RECYCLE_AFTER_GROWTH_BYTES = 64 * _MIB
TOO_COMPLEX = "This file is too complex to read; paste your résumé text instead."
UNREADABLE = "Could not read this file; paste your résumé text instead."


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None  # Missing, or "max" (no limit).


def memory_headroom_bytes(default: int, *, cgroup_root: Path = Path("/sys/fs/cgroup")) -> int:
    """How much more memory the child may use, given what the container has free."""
    limit = _read_int(cgroup_root / "memory.max")
    used = _read_int(cgroup_root / "memory.current")
    if limit is None or used is None:  # cgroup v1 layout
        limit = _read_int(cgroup_root / "memory" / "memory.limit_in_bytes")
        used = _read_int(cgroup_root / "memory" / "memory.usage_in_bytes")
    if limit is None or used is None or limit >= 1 << 60:
        return default
    free = limit - used - CONTAINER_MEMORY_RESERVE_BYTES
    return min(default, max(MIN_CHILD_MEMORY_HEADROOM_BYTES, free))


def _status_bytes(field: str) -> int | None:
    with (
        contextlib.suppress(OSError, ValueError),
        open("/proc/self/status", encoding="ascii") as fh,
    ):
        for line in fh:
            if line.startswith(field):
                return int(line.split()[1]) * 1024
    return None


def _oom_kill_first() -> bool:
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as fh:
            fh.write("1000")
    except OSError:
        return False
    return True


def _cap_memory(default_headroom: int) -> int | None:
    if not sys.platform.startswith("linux"):
        return None
    current = _status_bytes("VmSize:")
    if current is None:
        return None
    headroom = memory_headroom_bytes(default_headroom)
    try:
        import resource  # noqa: PLC0415  (POSIX only)

        resource.setrlimit(resource.RLIMIT_AS, (current + headroom, current + headroom))
    except Exception:  # noqa: BLE001
        return None
    return headroom


def serve(conn: Connection, target: str, default_headroom: int) -> None:
    linux = sys.platform.startswith("linux")
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError):
            os.nice(19)
    started = time.monotonic()
    module_name, func_name = target.split(":", 1)
    extract = getattr(importlib.import_module(module_name), func_name)
    from app.interview.documents import DocumentError  # noqa: PLC0415

    import_s = time.monotonic() - started
    oom_first = _oom_kill_first() if linux else False
    memory_cap = _cap_memory(default_headroom)
    conn.send(("ready", import_s, memory_cap, oom_first))
    baseline = _status_bytes("VmRSS:") if linux else None
    while True:
        try:
            data, filename = conn.recv()
        except (EOFError, OSError):
            return
        reply: tuple[Any, ...]
        try:
            result = extract(data, filename)
            reply = ("ok", result.text, result.pages, result.kind, list(result.warnings))
        except MemoryError:
            conn.send(("out_of_memory",))
            return  # What the parse left on the heap would shrink the room for the next one.
        except DocumentError as exc:
            reply = ("error", type(exc).__name__, str(exc))  # Our own wording, never file text.
        except Exception:  # noqa: BLE001
            reply = ("error", "InvalidDocumentError", UNREADABLE)
        conn.send(reply)
        rss = _status_bytes("VmRSS:") if baseline is not None else None
        if baseline is not None and rss is not None and rss - baseline > RECYCLE_AFTER_GROWTH_BYTES:
            return
