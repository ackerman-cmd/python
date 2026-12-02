"""Lifecycle of a bounded, single-dispatcher analysis service."""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import partial
from typing import Protocol
from uuid import UUID, uuid4

from school_lab.application.reporting import utc_now
from school_lab.domain.hashing import config_hash, submission_hash
from school_lab.domain.models import AnalysisContext, AnalysisReport, Submission

log = logging.getLogger(__name__)


class Status(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class QueueFull(Exception):
    """Admission would exceed the active plus waiting capacity."""


class KeyConflict(Exception):
    """An idempotency key already identifies a different analysis."""


@dataclass(frozen=True, slots=True)
class Work:
    submission: Submission
    context: AnalysisContext
    analyzer_id: str
    analyzer_version: str

    @property
    def fingerprint(self) -> tuple[str, str, str]:
        return submission_hash(self.submission), self.analyzer_id, config_hash(self.context)


@dataclass(frozen=True, slots=True)
class AnalysisJob:
    job_id: UUID
    submission_id: str
    submission_hash: str
    analyzer_id: str
    analyzer_version: str
    config_hash: str
    attempt_no: int
    status: Status
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_code: str | None = None

    @classmethod
    def pending(cls, work: Work, attempt: int) -> "AnalysisJob":
        digest, analyzer, config = work.fingerprint
        return cls(
            uuid4(),
            work.submission.submission_id,
            digest,
            analyzer,
            work.analyzer_version,
            config,
            attempt,
            Status.PENDING,
            utc_now(),
        )


class JobStore(Protocol):
    async def recover(self) -> None: ...
    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob: ...
    async def claim(self) -> tuple[AnalysisJob, Work] | None: ...
    async def get(self, job_id: UUID) -> AnalysisJob: ...
    async def finish(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None: ...


type Runner = Callable[[Work], Awaitable[AnalysisReport]]


class Dispatcher:
    """One asyncio loop owns admission notifications, live tasks and cancellation."""

    def __init__(
        self,
        store: JobStore,
        runner: Runner,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 20,
        timeout: float = 30.0,
    ) -> None:
        if concurrency_limit < 1 or queue_limit < 0 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected positive concurrency/timeout and nonnegative queue size")
        self.store = store
        self.runner = runner
        self.limit = concurrency_limit
        self.capacity = concurrency_limit + queue_limit
        self.timeout = timeout
        self._active: dict[UUID, asyncio.Task[None]] = {}
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._scheduler: asyncio.Task[None] | None = None
        self._closing = False

    async def start(self) -> None:
        if self._scheduler is not None:
            raise RuntimeError("Dispatcher already started")
        await self.store.recover()
        self._closing = False
        self._wake.set()
        self._scheduler = asyncio.create_task(self._dispatch())

    async def enqueue(self, work: Work, owner: str, key: str) -> AnalysisJob:
        if self._closing or self._scheduler is None:
            raise RuntimeError("Dispatcher is stopped")
        job = await self.store.admit(work, owner, key, self.capacity)
        self._wake.set()
        return job

    async def status(self, job_id: UUID) -> AnalysisJob:
        return await self.store.get(job_id)

    async def cancel(self, job_id: UUID) -> AnalysisJob:
        async with self._lock:
            await self.store.finish(job_id, Status.CANCELLED)
            task = self._active.get(job_id)
            if task is not None:
                # Exactly one cancellation, even for simultaneous HTTP cancellations.
                if not task.cancelling():
                    task.cancel()
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            return await self.status(job_id)

    async def close(self) -> None:
        self._closing = True
        self._wake.set()
        if self._scheduler is not None:
            await self._scheduler
            self._scheduler = None
        # Reap every local worker even if PostgreSQL is temporarily unavailable.
        # Uncommitted terminal transitions are resolved by recover() at startup.
        tasks = list(self._active.items())
        for _, task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
        for job_id, _ in tasks:
            await self.store.finish(job_id, Status.CANCELLED)

    async def _dispatch(self) -> None:
        while not self._closing:
            self._wake.clear()
            try:
                async with self._lock:
                    while len(self._active) < self.limit and not self._closing:
                        item = await self.store.claim()
                        if item is None:
                            break
                        job, work = item
                        task = asyncio.create_task(self._execute(job, work))
                        self._active[job.job_id] = task
                        task.add_done_callback(partial(self._released, job.job_id))
            except Exception:
                log.exception("Could not claim pending analysis")
            if not self._closing:
                # Also discovers a committed request whose caller disconnected before notify.
                try:
                    async with asyncio.timeout(1):
                        await self._wake.wait()
                except TimeoutError:
                    pass

    def _released(self, job_id: UUID, task: asyncio.Task[None]) -> None:
        self._active.pop(job_id)
        self._wake.set()
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("Could not persist analysis outcome for %s", job_id, exc_info=error)

    async def _execute(self, job: AnalysisJob, work: Work) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                report = await self.runner(work)
                # The sync AnalysisService validates findings inside the child.
                if (
                    report.submission_id,
                    report.submission_hash,
                    report.analyzer_id,
                    report.analyzer_version,
                    report.config_hash,
                ) != (
                    job.submission_id,
                    job.submission_hash,
                    job.analyzer_id,
                    job.analyzer_version,
                    job.config_hash,
                ):
                    raise ValueError("Report does not match this attempt")
        except TimeoutError:
            await self.store.finish(job.job_id, Status.TIMED_OUT, "timeout")
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.store.finish(job.job_id, Status.FAILED, "analysis_error")
        else:
            try:
                await self.store.finish(job.job_id, Status.SUCCEEDED, report=report)
            except Exception:
                log.exception("Report transaction failed for %s", job.job_id)
                await self.store.finish(job.job_id, Status.FAILED, "persistence_error")
