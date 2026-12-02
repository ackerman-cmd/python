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


class DispatcherUnavailable(RuntimeError):
    """The dispatcher cannot own or supervise new work."""


class ReportRejected(Exception):
    """The report cannot be committed even on a healthy connection."""


@dataclass(slots=True)
class ActiveJob:
    analysis: asyncio.Task[AnalysisReport]
    completion: asyncio.Task[None]

    def cancel(self) -> None:
        if not self.analysis.done() and not self.analysis.cancelling():
            self.analysis.cancel()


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
        self._active: dict[UUID, ActiveJob] = {}
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._scheduler: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        if self._scheduler is not None:
            raise RuntimeError("Dispatcher already started")
        await self.store.recover()
        self._stopping = asyncio.Event()
        self._wake.set()
        self._scheduler = asyncio.create_task(self._dispatch())

    async def enqueue(self, work: Work, owner: str, key: str) -> AnalysisJob:
        if self._stopping.is_set() or self._scheduler is None:
            raise DispatcherUnavailable("Dispatcher is stopped")
        job = await self.store.admit(work, owner, key, self.capacity)
        self._wake.set()
        return job

    async def status(self, job_id: UUID) -> AnalysisJob:
        return await self.store.get(job_id)

    async def cancel(self, job_id: UUID) -> AnalysisJob:
        async with self._lock:
            active = self._active.get(job_id)
            if active is None:
                await self.store.finish(job_id, Status.CANCELLED)
            else:
                active.cancel()
        if active is not None:
            await self._join([active])
        return await self.status(job_id)

    async def _join(self, active: list[ActiveJob]) -> None:
        results = await asyncio.shield(
            asyncio.gather(*(item.completion for item in active), return_exceptions=True)
        )
        for result in results:
            if isinstance(result, Exception):
                raise result

    async def close(self) -> None:
        self._stopping.set()
        self._wake.set()
        if self._scheduler is not None:
            await self._scheduler
            self._scheduler = None
        active = list(self._active.values())
        for item in active:
            item.cancel()
        await self._join(active)

    async def _dispatch(self) -> None:
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                async with self._lock:
                    while len(self._active) < self.limit and not self._stopping.is_set():
                        item = await self.store.claim()
                        if item is None:
                            break
                        job, work = item
                        analysis = asyncio.create_task(self._analyze(job, work))
                        completion = asyncio.create_task(self._complete(job.job_id, analysis))
                        self._active[job.job_id] = ActiveJob(analysis, completion)
                        completion.add_done_callback(partial(self._released, job.job_id))
            except Exception:
                log.exception("Could not claim pending analysis")
            if not self._stopping.is_set():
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

    async def _analyze(self, job: AnalysisJob, work: Work) -> AnalysisReport:
        report = await self.runner(work)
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
        return report

    async def _complete(self, job_id: UUID, analysis: asyncio.Task[AnalysisReport]) -> None:
        done, _ = await asyncio.wait({analysis}, timeout=self.timeout)
        timed_out = not done and not analysis.cancelling()
        if timed_out:
            analysis.cancel()
        try:
            report = await analysis
        except asyncio.CancelledError:
            if timed_out:
                await self._persist(job_id, Status.TIMED_OUT, "timeout")
            else:
                await self._persist(job_id, Status.CANCELLED)
            raise
        except TimeoutError:
            await self._persist(job_id, Status.TIMED_OUT, "timeout")
        except Exception:
            await self._persist(job_id, Status.FAILED, "analysis_error")
        else:
            if timed_out:
                await self._persist(job_id, Status.TIMED_OUT, "timeout")
            elif analysis.cancelling():
                await self._persist(job_id, Status.CANCELLED)
            else:
                await self._persist(job_id, Status.SUCCEEDED, report=report)

    async def _persist(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None:
        delay = 0.1
        while True:
            try:
                await self.store.finish(job_id, status, code, report)
                return
            except DispatcherUnavailable:
                raise
            except ReportRejected:
                if status != Status.SUCCEEDED:
                    raise
                status, code, report = Status.FAILED, "persistence_error", None
            except Exception:
                if self._stopping.is_set():
                    raise
                log.exception("Retrying the outcome of job %s", job_id)
                try:
                    async with asyncio.timeout(delay):
                        await self._stopping.wait()
                except TimeoutError:
                    pass
                delay = min(2.0, delay * 2)
