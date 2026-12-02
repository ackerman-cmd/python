from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from school_lab.application.jobs import AnalysisJob, Dispatcher, Work
from school_lab.application.registry import AnalyzerRegistry
from school_lab.domain.hashing import stable_hash, submission_hash
from school_lab.domain.models import Acceptance, AnalysisContext, Assignment, Submission


@dataclass(frozen=True, slots=True)
class Principal:
    role: Literal["student", "teacher"]
    subject: str
    assignments: tuple[str, ...] = ()

    def sees(self, submission: Submission) -> bool:
        if self.role == "student":
            return self.subject == submission.student_id
        return submission.assignment_id in self.assignments


class SubmissionRecords(Protocol):
    async def accept(self, submission: Submission) -> tuple[Submission, bool]: ...
    async def submission(self, submission_id: str) -> Submission: ...
    async def reports(self, submission_id: str) -> list[dict[str, object]]: ...


class SubmissionRequestError(Exception):
    def __init__(
        self,
        code: Literal[
            "not_found",
            "submission_conflict",
            "assignment_unavailable",
            "unknown_analyzer",
            "invalid_submission_id",
        ],
    ) -> None:
        super().__init__(code)
        self.code = code


class SubmissionWorkflow:
    def __init__(
        self,
        records: SubmissionRecords,
        dispatcher: Dispatcher,
        registry: AnalyzerRegistry,
        assignments: Mapping[str, Assignment],
        config_version: str,
    ) -> None:
        self.records = records
        self.dispatcher = dispatcher
        self.registry = registry
        self.assignments = assignments
        self.config_version = config_version

    @staticmethod
    def _valid_id(value: str) -> bool:
        return "\x00" not in value and len(value.encode()) <= 512

    async def accept(self, value: Submission, user: Principal) -> Acceptance:
        if not user.sees(value) or value.assignment_id not in self.assignments:
            raise SubmissionRequestError("not_found")
        if not self._valid_id(value.submission_id):
            raise SubmissionRequestError("invalid_submission_id")
        original, created = await self.records.accept(value)
        if not user.sees(original):
            raise SubmissionRequestError("not_found")
        if value != original:
            raise SubmissionRequestError("submission_conflict")
        return Acceptance(
            "accepted" if created else "duplicate", original, submission_hash(original)
        )

    async def _accessible(self, submission_id: str, user: Principal) -> Submission:
        if not self._valid_id(submission_id):
            raise SubmissionRequestError("not_found")
        try:
            value = await self.records.submission(submission_id)
        except KeyError:
            raise SubmissionRequestError("not_found") from None
        if not user.sees(value):
            raise SubmissionRequestError("not_found")
        return value

    async def enqueue(
        self, submission_id: str, analyzer_id: str, key: str, user: Principal
    ) -> AnalysisJob:
        value = await self._accessible(submission_id, user)
        if analyzer_id not in self.registry.names:
            raise SubmissionRequestError("unknown_analyzer")
        assignment = self.assignments.get(value.assignment_id)
        if assignment is None:
            raise SubmissionRequestError("assignment_unavailable")
        analyzer = self.registry.create(analyzer_id)
        work = Work(
            value,
            AnalysisContext(assignment, self.config_version),
            analyzer.analyzer_id,
            analyzer.analyzer_version,
        )
        return await self.dispatcher.enqueue(work, stable_hash([user.role, user.subject]), key)

    async def job(self, job_id: UUID, user: Principal) -> AnalysisJob:
        try:
            job = await self.dispatcher.status(job_id)
        except KeyError:
            raise SubmissionRequestError("not_found") from None
        await self._accessible(job.submission_id, user)
        return job

    async def reports(self, submission_id: str, user: Principal) -> list[dict[str, object]]:
        await self._accessible(submission_id, user)
        return await self.records.reports(submission_id)

    async def cancel(self, job_id: UUID, user: Principal) -> AnalysisJob:
        await self.job(job_id, user)
        return await self.dispatcher.cancel(job_id)
