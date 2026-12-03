from typing import Protocol
from uuid import uuid4

from school_lab.application.reporting import utc_now
from school_lab.application.submissions import Principal, SubmissionRequestError
from school_lab.domain.decisions import (
    DecisionFeedback,
    DecisionOutcome,
    TeacherDecision,
    validate_decision,
)
from school_lab.domain.models import Submission


class DecisionRecords(Protocol):
    async def report_submission(self, report_id: str) -> Submission: ...
    async def append(self, decision: TeacherDecision) -> None: ...
    async def decisions(self, report_id: str) -> list[TeacherDecision]: ...


class DecisionWorkflow:
    def __init__(self, records: DecisionRecords) -> None:
        self.records = records

    async def _authorize(self, report_id: str, user: Principal, *, teacher_only: bool) -> None:
        if teacher_only and user.role != "teacher":
            raise SubmissionRequestError("not_found")
        if not report_id or "\x00" in report_id or len(report_id.encode()) > 512:
            raise SubmissionRequestError("not_found")
        try:
            submission = await self.records.report_submission(report_id)
        except KeyError:
            raise SubmissionRequestError("not_found") from None
        if not user.sees(submission):
            raise SubmissionRequestError("not_found")

    async def decide(
        self, report_id: str, outcome: DecisionOutcome, rationale: str, user: Principal
    ) -> TeacherDecision:
        await self._authorize(report_id, user, teacher_only=True)
        validate_decision(outcome, rationale)
        value = TeacherDecision(
            uuid4(), report_id, user.subject, outcome, rationale.strip(), utc_now()
        )
        await self.records.append(value)
        return value

    async def history(self, report_id: str, user: Principal) -> list[TeacherDecision]:
        await self._authorize(report_id, user, teacher_only=True)
        return await self.records.decisions(report_id)

    async def feedback(self, report_id: str, user: Principal) -> list[DecisionFeedback]:
        await self._authorize(report_id, user, teacher_only=False)
        values = await self.records.decisions(report_id)
        return [
            DecisionFeedback(
                value.decision_id,
                value.report_id,
                value.outcome,
                value.rationale,
                value.created_at,
            )
            for value in values
        ]
