"""Stand-in parsers the isolated-parse tests load in the child process by module path."""

from __future__ import annotations

import os
import time

from app.interview.documents import ExtractResult, ScannedDocumentError


def misbehave(data: bytes, filename: str) -> ExtractResult:
    if filename == "hang.pdf":
        time.sleep(60)
    if filename == "die.pdf":
        os._exit(3)
    if filename == "boom.pdf":
        raise RuntimeError("candidate secret text")
    if filename == "oom.pdf":
        raise MemoryError
    if filename == "scanned.pdf":
        raise ScannedDocumentError("Too little readable text found in PDF; paste your résumé text.")
    return ExtractResult(text="read in a child process", pages=1, kind="pdf")
