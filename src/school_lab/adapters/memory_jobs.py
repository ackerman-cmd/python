"""Stage A store. All state belongs to one event loop and one process."""

from dataclasses import replace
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

    async def recover(self) -> None:
        for job in list(self.jobs.values()):
            if job.status == Status.RUNNING:
                await self.finish(job.job_id, Status.FAILED, "interrupted")

    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob:
        if (prior := self.keys.get((owner, key))) is not None:
            if self.work[prior].fingerprint != work.fingerprint:
                raise KeyConflict
            return self.jobs[prior]
        live = sum(job.status in (Status.PENDING, Status.RUNNING) for job in self.jobs.values())
        if live >= capacity:
            raise QueueFull
        fingerprint = work.fingerprint
        attempt = 1 + sum(
            (j.submission_hash, j.analyzer_id, j.config_hash) == fingerprint
            for j in self.jobs.values()
        )
        job = AnalysisJob.pending(work, attempt)
        self.jobs[job.job_id] = job
        self.work[job.job_id] = work
        self.keys[owner, key] = job.job_id
        return job

    async def claim(self) -> tuple[AnalysisJob, Work] | None:
        for job_id, job in self.jobs.items():
            if job.status == Status.PENDING:
                running = replace(job, status=Status.RUNNING, started_at=utc_now())
                self.jobs[job_id] = running
                return running, self.work[job_id]
        return None

    async def get(self, job_id: UUID) -> AnalysisJob:
        return self.jobs[job_id]

    async def finish(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None:
        job = self.jobs[job_id]
        if job.status != Status.RUNNING and not (
            job.status == Status.PENDING and status == Status.CANCELLED
        ):
            return
        if status == Status.SUCCEEDED:
            if report is None:
                raise ValueError("Missing report")
            self.reports[job_id] = report
        self.jobs[job_id] = replace(job, status=status, finished_at=utc_now(), error_code=code)
