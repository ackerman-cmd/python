from dataclasses import replace
from datetime import datetime
from uuid import UUID

from school_lab.application.jobs import AnalysisJob, KeyConflict, QueueFull, Status, Work
from school_lab.application.reporting import utc_now
from school_lab.domain.models import AnalysisReport


class MemoryJobs:
    def __init__(self) -> None:
        self.jobs: dict[UUID, AnalysisJob] = {}
        self.work: dict[UUID, Work] = {}
        self.keys: dict[tuple[str, str], UUID] = {}
        self.reports: dict[UUID, AnalysisReport] = {}
        self.executions: dict[UUID, list[dict[str, object]]] = {}

    async def recover(self, max_attempts: int = 1) -> None:
        for job in list(self.jobs.values()):
            if job.status == Status.RUNNING:
                if job.execution_no < max_attempts:
                    await self.retry(job.job_id, "interrupted", utc_now(), max_attempts)
                else:
                    await self.finish(job.job_id, Status.FAILED, "interrupted")

    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob:
        if (prior := self.keys.get((owner, key))) is not None:
            if self.work[prior].fingerprint != work.fingerprint:
                raise KeyConflict
            return self.jobs[prior]
        live = sum(
            job.status in (Status.PENDING, Status.RUNNING, Status.RETRY_WAIT)
            for job in self.jobs.values()
        )
        if live >= capacity:
            raise QueueFull
        fingerprint = work.fingerprint
        attempt = 1 + sum(
            (j.submission_hash, j.analyzer_id, j.config_hash) == fingerprint
            for j in self.jobs.values()
        )
        job = AnalysisJob.pending(work, attempt)
        job = replace(job, correlation_id=str(job.job_id))
        self.jobs[job.job_id] = job
        self.work[job.job_id] = work
        self.keys[owner, key] = job.job_id
        self.executions[job.job_id] = []
        return job

    async def claim(self) -> tuple[AnalysisJob, Work] | None:
        for job_id, job in self.jobs.items():
            if job.status == Status.PENDING or (
                job.status == Status.RETRY_WAIT
                and job.next_retry_at is not None
                and job.next_retry_at <= utc_now()
            ):
                running = replace(
                    job,
                    status=Status.RUNNING,
                    started_at=utc_now(),
                    execution_no=job.execution_no + 1,
                    finished_at=None,
                    next_retry_at=None,
                    error_code=None,
                )
                self.jobs[job_id] = running
                self.executions[job_id].append(
                    {
                        "attempt_no": running.execution_no,
                        "status": Status.RUNNING,
                        "started_at": running.started_at,
                        "finished_at": None,
                        "error_code": None,
                    }
                )
                return running, self.work[job_id]
        return None

    async def get(self, job_id: UUID) -> AnalysisJob:
        return self.jobs[job_id]

    async def retry(
        self, job_id: UUID, code: str, next_retry_at: datetime, max_attempts: int
    ) -> None:
        job = self.jobs[job_id]
        if job.status != Status.RUNNING:
            return
        self.executions[job_id][-1].update(
            status="interrupted" if code == "interrupted" else Status.FAILED,
            error_code=code,
            finished_at=utc_now(),
        )
        status = Status.RETRY_WAIT if job.execution_no < max_attempts else Status.FAILED
        self.jobs[job_id] = replace(
            job,
            status=status,
            error_code=code,
            next_retry_at=next_retry_at if status == Status.RETRY_WAIT else None,
            finished_at=None if status == Status.RETRY_WAIT else utc_now(),
        )

    async def history(self, job_id: UUID) -> list[dict[str, object]]:
        return [dict(row) for row in self.executions[job_id]]

    async def finish(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None:
        job = self.jobs[job_id]
        if job.status != Status.RUNNING and not (
            job.status in (Status.PENDING, Status.RETRY_WAIT) and status == Status.CANCELLED
        ):
            return
        if status == Status.SUCCEEDED:
            if report is None:
                raise ValueError("Missing report")
            self.reports[job_id] = report
        finished_at = utc_now()
        if self.executions[job_id] and self.executions[job_id][-1]["status"] == Status.RUNNING:
            self.executions[job_id][-1].update(
                status=status, finished_at=finished_at, error_code=code
            )
        self.jobs[job_id] = replace(
            job, status=status, finished_at=finished_at, error_code=code, next_retry_at=None
        )
