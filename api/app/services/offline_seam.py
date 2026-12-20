"""Lazy adapter seam for sibling offline modules (documents, planner, sample)."""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.config import Settings
from app.core.ports import QuotaLedger
from app.core.types import InterviewPlan

ExtractFn = Callable[[bytes, str], Any]
PrepareFn = Callable[[str, str, Settings], tuple[str, str, dict[str, bool]]]
PlanFn = Callable[..., Awaitable[InterviewPlan]]
SampleFn = Callable[[], tuple[str, str, InterviewPlan]]


def _default_extract_text(data: bytes, filename: str, cancel: threading.Event | None = None) -> Any:
    from app.interview.documents import extract_text

    return extract_text(data, filename, cancel=cancel)


def _default_prepare_inputs(
    resume_text: str, jd_text: str, settings: Settings
) -> tuple[str, str, dict[str, bool]]:
    from app.interview.documents import prepare_inputs

    return prepare_inputs(resume_text, jd_text, settings)


async def _default_build_plan(
    resume_text: str,
    jd_text: str,
    prefs: dict[str, Any],
    *,
    ledger: QuotaLedger | None = None,
    settings: Settings | None = None,
) -> InterviewPlan:
    from app.interview.planner import build_plan

    return await build_plan(resume_text, jd_text, prefs, ledger=ledger, settings=settings)


def _default_load_sample() -> tuple[str, str, InterviewPlan]:
    from app.interview.sample import load_sample

    return load_sample()


@dataclass(slots=True)
class OfflineAdapters:
    """Injectable seam for document extraction, input prep, planning, and sample persona."""

    extract_text: ExtractFn | None = None
    prepare_inputs: PrepareFn | None = None
    build_plan: PlanFn | None = None
    load_sample: SampleFn | None = None

    def extract(self, data: bytes, filename: str, cancel: threading.Event | None = None) -> Any:
        if self.extract_text is not None:
            return self.extract_text(data, filename)
        return _default_extract_text(data, filename, cancel)

    def prepare(
        self, resume_text: str, jd_text: str, settings: Settings
    ) -> tuple[str, str, dict[str, bool]]:
        fn = self.prepare_inputs or _default_prepare_inputs
        return fn(resume_text, jd_text, settings)

    async def plan(
        self,
        resume_text: str,
        jd_text: str,
        prefs: dict[str, Any],
        *,
        ledger: QuotaLedger | None,
        settings: Settings,
    ) -> InterviewPlan:
        if self.build_plan is not None:
            return await self.build_plan(resume_text, jd_text, prefs, ledger=ledger)
        return await _default_build_plan(
            resume_text, jd_text, prefs, ledger=ledger, settings=settings
        )

    def sample(self) -> tuple[str, str, InterviewPlan]:
        fn = self.load_sample or _default_load_sample
        return fn()
