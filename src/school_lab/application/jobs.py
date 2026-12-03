import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Protocol
from uuid import UUID, uuid4

from school_lab.application.reporting import utc_now
from school_lab.application.retry import RetryPolicy, is_transient
from school_lab.domain.errors import InvalidSource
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
    RETRY_WAIT = "retry_wait"


class QueueFull(Exception):
    pass


class KeyConflict(Exception):
    pass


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
    execution_no: int = 0
    correlation_id: str = ""
    next_retry_at: datetime | None = None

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


def record_event(job: AnalysisJob, status: str, code: str | None = None) -> None:
    duration = (utc_now() - (job.started_at or job.created_at)).total_seconds() * 1000
    log.info(
        json.dumps(
            {
                "correlation_id": job.correlation_id or str(job.job_id),
                "job_id": str(job.job_id),
                "attempt_no": job.execution_no,
                "status": status,
                "duration_ms": round(duration, 3),
                "error_code": code,
                "analyzer_version": job.analyzer_version,
            }
        )
    )


class JobStore(Protocol):
    async def recover(self, max_attempts: int = 1) -> None: ...
    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob: ...
    async def claim(self) -> tuple[AnalysisJob, Work] | None: ...
    async def get(self, job_id: UUID) -> AnalysisJob: ...
    async def retry(
        self, job_id: UUID, code: str, next_retry_at: datetime, max_attempts: int
    ) -> None: ...
    async def finish(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None: ...


class DispatcherUnavailable(RuntimeError):
    pass


class ReportRejected(Exception):
    pass


@dataclass(slots=True)
class ActiveJob:
    analysis: asyncio.Task[AnalysisReport]
    completion: asyncio.Task[None]
    cancel_requested: bool = False
    job: AnalysisJob | None = None

    def cancel(self) -> None:
        self.cancel_requested = True
        if not self.analysis.done() and not self.analysis.cancelling():
            self.analysis.cancel()


type Runner = Callable[[Work], Awaitable[AnalysisReport]]


class Dispatcher:
    def __init__(
        self,
        store: JobStore,
        runner: Runner,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 20,
        timeout: float = 30.0,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        if concurrency_limit < 1 or queue_limit < 0 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected positive concurrency/timeout and nonnegative queue size")
        self.store = store
        self.runner = runner
        self.limit = concurrency_limit
        self.capacity = concurrency_limit + queue_limit
        self.timeout = timeout
        self.retry_policy = retry_policy or RetryPolicy()
        self._unavailable = False
        self._recovering = False
        self.recovery_needed = asyncio.Event()
        self._active: dict[UUID, ActiveJob] = {}
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._scheduler: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        if self._scheduler is not None:
            raise RuntimeError("Dispatcher already started")
        await self.store.recover(self.retry_policy.max_attempts)
        self._unavailable = False
        self._recovering = False
        self.recovery_needed.clear()
        self._stopping = asyncio.Event()
        self._wake.set()
        self._scheduler = asyncio.create_task(self._dispatch())

    async def enqueue(self, work: Work, owner: str, key: str) -> AnalysisJob:
        if not self.ready:
            raise DispatcherUnavailable("Dispatcher is stopped")
        job = await self.store.admit(work, owner, key, self.capacity)
        self._wake.set()
        return job

    @property
    def ready(self) -> bool:
        return self._scheduler is not None and not self._stopping.is_set() and not self._unavailable

    async def status(self, job_id: UUID) -> AnalysisJob:
        return await self.store.get(job_id)

    async def cancel(self, job_id: UUID) -> AnalysisJob:
        async with self._lock:
            active = self._active.get(job_id)
            if active is None:
                await self.store.finish(job_id, Status.CANCELLED)
            else:
                active.cancel()
                current = await self.store.get(job_id)
                if current.status == Status.RETRY_WAIT:
                    await self.store.finish(job_id, Status.CANCELLED)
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

    async def close(self, *, interrupted: bool = False) -> None:
        self._recovering = interrupted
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
                        record_event(job, "running")
                        completion = asyncio.create_task(self._complete(job, analysis))
                        self._active[job.job_id] = ActiveJob(analysis, completion, job=job)
                        completion.add_done_callback(partial(self._released, job.job_id))
            except Exception:
                self._unavailable = True
                self.recovery_needed.set()
                log.error("Dispatcher cannot access durable jobs")
            if not self._stopping.is_set():
                try:
                    async with asyncio.timeout(1):
                        await self._wake.wait()
                except TimeoutError:
                    pass

    def _released(self, job_id: UUID, task: asyncio.Task[None]) -> None:
        active = self._active.pop(job_id)
        self._wake.set()
        if not task.cancelled() and task.exception() is not None:
            self._unavailable = True
            self.recovery_needed.set()
            if active.job is not None:
                record_event(active.job, "persistence_unavailable", "persistence_error")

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

    async def _complete(self, job: AnalysisJob, analysis: asyncio.Task[AnalysisReport]) -> None:
        job_id = job.job_id
        done, _ = await asyncio.wait({analysis}, timeout=self.timeout)
        timed_out = not done and not analysis.cancelling()
        if timed_out:
            analysis.cancel()
        try:
            report = await analysis
        except asyncio.CancelledError:
            if self._recovering:
                record_event(job, "interrupted", "interrupted")
                raise
            if timed_out:
                await self._persist(job_id, Status.TIMED_OUT, "timeout")
                record_event(job, Status.TIMED_OUT, "timeout")
            else:
                await self._persist(job_id, Status.CANCELLED)
                record_event(job, Status.CANCELLED)
            raise
        except TimeoutError:
            await self._persist(job_id, Status.TIMED_OUT, "timeout")
            record_event(job, Status.TIMED_OUT, "timeout")
        except Exception as error:
            if is_transient(error) and job.execution_no < self.retry_policy.max_attempts:
                next_at = utc_now() + timedelta(seconds=self.retry_policy.delay(job.execution_no))
                async with self._lock:
                    if self._active[job_id].cancel_requested:
                        await self._persist(job_id, Status.CANCELLED)
                        record_event(job, Status.CANCELLED)
                    else:
                        await self.store.retry(
                            job_id, "transient_error", next_at, self.retry_policy.max_attempts
                        )
                        record_event(job, Status.RETRY_WAIT, "transient_error")
            else:
                if isinstance(error, InvalidSource):
                    code = "invalid_code"
                else:
                    code = "retries_exhausted" if is_transient(error) else "analysis_error"
                await self._persist(job_id, Status.FAILED, code)
                record_event(job, Status.FAILED, code)
        else:
            if timed_out:
                await self._persist(job_id, Status.TIMED_OUT, "timeout")
                record_event(job, Status.TIMED_OUT, "timeout")
            elif analysis.cancelling():
                await self._persist(job_id, Status.CANCELLED)
                record_event(job, Status.CANCELLED)
            else:
                status, effective_code = await self._persist(
                    job_id, Status.SUCCEEDED, report=report
                )
                record_event(job, status, effective_code)

    async def _persist(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> tuple[Status, str | None]:
        for attempt in range(1, self.retry_policy.max_attempts + 1):
            try:
                await self.store.finish(job_id, status, code, report)
                return status, code
            except DispatcherUnavailable:
                raise
            except ReportRejected:
                if status != Status.SUCCEEDED:
                    raise
                return await self._persist(job_id, Status.FAILED, "persistence_error")
            except Exception as error:
                if self._stopping.is_set() or not is_transient(error):
                    raise
                if attempt == self.retry_policy.max_attempts:
                    raise
                log.warning("Retrying durable write for job %s", job_id)
                try:
                    async with asyncio.timeout(self.retry_policy.delay(attempt)):
                        await self._stopping.wait()
                except TimeoutError:
                    pass
        raise DispatcherUnavailable("Durable write attempts exhausted")
