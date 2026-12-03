from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from school_lab.adapters.database import Attempt, Base, Original, SavedReport
from school_lab.adapters.dto import parse_submission
from school_lab.domain.decisions import DecisionOutcome, TeacherDecision
from school_lab.domain.models import Submission


class SavedDecision(Base):
    __tablename__ = "teacher_decisions"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('no_issue','needs_clarification','policy_violation')",
            name="ck_decision_outcome",
        ),
        CheckConstraint(
            "outcome <> 'policy_violation' OR length(trim(rationale)) > 0",
            name="ck_decision_rationale",
        ),
        CheckConstraint("length(rationale) <= 4000", name="ck_decision_rationale_length"),
        Index("ix_decision_report", "report_id", "created_at", "decision_id"),
    )

    decision_id: Mapped[UUID] = mapped_column(primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.report_id"))
    teacher_id: Mapped[str]
    outcome: Mapped[str]
    rationale: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def snapshot(self) -> TeacherDecision:
        return TeacherDecision(
            self.decision_id,
            self.report_id,
            self.teacher_id,
            cast(DecisionOutcome, self.outcome),
            self.rationale,
            self.created_at,
        )


class PostgresDecisions:
    def __init__(self, engine: AsyncEngine) -> None:
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def report_submission(self, report_id: str) -> Submission:
        async with self.sessions() as session:
            payload = await session.scalar(
                select(Original.payload)
                .join(Attempt, Attempt.submission_id == Original.submission_id)
                .join(SavedReport, SavedReport.job_id == Attempt.job_id)
                .where(SavedReport.report_id == report_id)
            )
            if payload is None:
                raise KeyError(report_id)
            return parse_submission(payload)

    async def append(self, decision: TeacherDecision) -> None:
        async with self.sessions.begin() as session:
            session.add(
                SavedDecision(
                    decision_id=decision.decision_id,
                    report_id=decision.report_id,
                    teacher_id=decision.teacher_id,
                    outcome=decision.outcome,
                    rationale=decision.rationale,
                    created_at=decision.created_at,
                )
            )

    async def decisions(self, report_id: str) -> list[TeacherDecision]:
        async with self.sessions() as session:
            values = await session.scalars(
                select(SavedDecision)
                .where(SavedDecision.report_id == report_id)
                .order_by(SavedDecision.created_at, SavedDecision.decision_id)
            )
            return [value.snapshot() for value in values]
