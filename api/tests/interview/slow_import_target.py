"""A parser whose module takes a while to import, like the real one on a cold 0.1 vCPU."""

from __future__ import annotations

import time

from app.interview.documents import ExtractResult

time.sleep(2.0)


def extract(data: bytes, filename: str) -> ExtractResult:
    return ExtractResult(text="read after a slow start", pages=1, kind="pdf")
