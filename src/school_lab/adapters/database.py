"""PostgreSQL storage. Every operation owns its session and transaction."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from school_lab.adapters.dto import parse_assignment, parse_submission
from school_lab.application.jobs import AnalysisJob, KeyConflict, QueueFull, Status, Work
from school_lab.application.reporting import utc_now
from school_lab.domain.hashing import submission_hash
from school_lab.domain.models import AnalysisContext, AnalysisReport, Submission


class Base(DeclarativeBase):
    pass


class Original(Base):
    __tablename__ = "submissions"

    submission_id: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, object]] = mapped_column(JSON)


class Attempt(Base):
    __tablename__ = "analysis_jobs"
    __table_args__ = (
        UniqueConstraint("owner", "request_key", name="uq_job_request"),
        UniqueConstraint(
            "submission_hash", "analyzer_id", "config_hash", "attempt_no", name="uq_job_attempt"
        ),
        CheckConstraint("attempt_no >= 1", name="ck_job_attempt"),
        CheckConstraint(
            "status IN ('pending','running','succeeded','failed','cancelled','timed_out')",
            name="ck_job_status",
        ),
        Index("ix_job_dispatch", "status", "created_at", "job_id"),
        Index("ix_job_submission", "submission_id"),
    )

    job_id: Mapped[UUID] = mapped_column(primary_key=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.submission_id"))
    submission_hash: Mapped[str] = mapped_column(String(64))
    analyzer_id: Mapped[str]
    analyzer_version: Mapped[str]
    config_hash: Mapped[str] = mapped_column(String(64))
    assignment: Mapped[dict[str, object]] = mapped_column(JSON)
    config_version: Mapped[str]
    owner: Mapped[str]
    request_key: Mapped[str]
    attempt_no: Mapped[int]
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None]

    def snapshot(self) -> AnalysisJob:
        return AnalysisJob(
            self.job_id,
            self.submission_id,
            self.submission_hash,
            self.analyzer_id,
            self.analyzer_version,
            self.config_hash,
            self.attempt_no,
            Status(self.status),
            self.created_at,
            self.started_at,
            self.finished_at,
            self.error_code,
        )


class SavedReport(Base):
    __tablename__ = "analysis_reports"

    job_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_jobs.job_id"), primary_key=True)
    report_id: Mapped[str] = mapped_column(unique=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSON)


class PostgresJobs:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    @classmethod
    def connect(cls, url: str) -> "PostgresJobs":
        return cls(create_async_engine(url, pool_pre_ping=True))

    @asynccontextmanager
    async def leadership(self) -> AsyncIterator[None]:
        """Only the owner may recover running attempts and supervise workers."""
        expr = "hashtextextended(current_schema(), 3001)"
        async with self.engine.connect() as conn:
            if not await conn.scalar(text(f"SELECT pg_try_advisory_lock({expr})")):
                raise RuntimeError("A dispatcher is already active in this database schema")
            await conn.commit()
            try:
                yield
            finally:
                await conn.execute(text(f"SELECT pg_advisory_unlock({expr})"))

    async def accept(self, submission: Submission) -> tuple[Submission, bool]:
        """Insert once. On collision return the original for authorization and comparison."""
        async with self.sessions.begin() as session:
            stmt = insert(Original).values(
                submission_id=submission.submission_id,
                digest=submission_hash(submission),
                payload=asdict(submission),
            )
            inserted = await session.scalar(
                stmt.on_conflict_do_nothing().returning(Original.submission_id)
            )
            if inserted is not None:
                return submission, True
            row = await session.get_one(Original, submission.submission_id)
            return parse_submission(row.payload), False

    async def submission(self, submission_id: str) -> Submission:
        async with self.sessions() as session:
            row = await session.get(Original, submission_id)
            if row is None:
                raise KeyError(submission_id)
            return parse_submission(row.payload)

    async def recover(self) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                update(Attempt)
                .where(Attempt.status == Status.RUNNING)
                .values(status=Status.FAILED, error_code="interrupted", finished_at=utc_now())
            )

    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob:
        digest, analyzer, config = work.fingerprint
        async with self.sessions.begin() as session:
            # The count, attempt number and insert form one admission decision, even
            # for concurrent callers using separate connections and different keys.
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 3002))")
            )
            prior = await session.scalar(
                select(Attempt).where(Attempt.owner == owner, Attempt.request_key == key)
            )
            if prior is not None:
                if (prior.submission_hash, prior.analyzer_id, prior.config_hash) != (
                    digest,
                    analyzer,
                    config,
                ):
                    raise KeyConflict
                return prior.snapshot()
            live = await session.scalar(
                select(func.count())
                .select_from(Attempt)
                .where(Attempt.status.in_((Status.PENDING, Status.RUNNING)))
            )
            if live is not None and live >= capacity:
                raise QueueFull
            last = await session.scalar(
                select(func.max(Attempt.attempt_no)).where(
                    Attempt.submission_hash == digest,
                    Attempt.analyzer_id == analyzer,
                    Attempt.config_hash == config,
                )
            )
            job = AnalysisJob.pending(work, (last or 0) + 1)
            session.add(
                Attempt(
                    **asdict(job),
                    owner=owner,
                    request_key=key,
                    assignment=asdict(work.context.assignment),
                    config_version=work.context.config_version,
                )
            )
            return job

    async def claim(self) -> tuple[AnalysisJob, Work] | None:
        async with self.sessions.begin() as session:
            row = await session.scalar(
                select(Attempt)
                .where(Attempt.status == Status.PENDING)
                .order_by(Attempt.created_at, Attempt.job_id)
                .limit(1)
                .with_for_update()
            )
            if row is None:
                return None
            original = await session.get_one(Original, row.submission_id)
            context = AnalysisContext(parse_assignment(row.assignment), row.config_version)
            work = Work(
                parse_submission(original.payload), context, row.analyzer_id, row.analyzer_version
            )
            row.status, row.started_at = Status.RUNNING, utc_now()
            return row.snapshot(), work

    async def get(self, job_id: UUID) -> AnalysisJob:
        async with self.sessions() as session:
            row = await session.get(Attempt, job_id)
            if row is None:
                raise KeyError(job_id)
            return row.snapshot()

    async def finish(
        self,
        job_id: UUID,
        status: Status,
        code: str | None = None,
        report: AnalysisReport | None = None,
    ) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(Attempt, job_id, with_for_update=True)
            if row is None:
                raise KeyError(job_id)
            if row.status != Status.RUNNING and not (
                row.status == Status.PENDING and status == Status.CANCELLED
            ):
                return
            row.status, row.finished_at, row.error_code = status, utc_now(), code
            if status == Status.SUCCEEDED:
                if report is None:
                    raise ValueError("Missing report")
                session.add(
                    SavedReport(job_id=job_id, report_id=report.report_id, payload=asdict(report))
                )

    async def reports(self, submission_id: str) -> list[dict[str, object]]:
        async with self.sessions() as session:
            result = await session.scalars(
                select(SavedReport.payload)
                .join(Attempt)
                .where(Attempt.submission_id == submission_id)
                .order_by(Attempt.created_at, Attempt.job_id)
            )
            return list(result)
