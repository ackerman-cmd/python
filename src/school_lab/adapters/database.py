import asyncio
import json
from collections.abc import AsyncIterator, Callable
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
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from school_lab.adapters.database_errors import database_unavailable
from school_lab.adapters.dto import parse_assignment, parse_submission
from school_lab.application.jobs import (
    AnalysisJob,
    DispatcherUnavailable,
    KeyConflict,
    QueueFull,
    ReportRejected,
    Status,
    Work,
    record_event,
)
from school_lab.application.reporting import utc_now
from school_lab.application.retry import TransientFailure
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
            "status IN ('pending','running','succeeded','failed',"
            "'cancelled','timed_out','retry_wait')",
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
    execution_no: Mapped[int] = mapped_column(default=0)
    correlation_id: Mapped[str]
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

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
            self.execution_no,
            self.correlation_id,
            self.next_retry_at,
        )


class SavedReport(Base):
    __tablename__ = "analysis_reports"

    job_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_jobs.job_id"), primary_key=True)
    report_id: Mapped[str] = mapped_column(unique=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSON)


class Execution(Base):
    __tablename__ = "job_attempts"
    __table_args__ = (CheckConstraint("attempt_no >= 1", name="ck_execution_attempt"),)

    job_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_jobs.job_id"), primary_key=True)
    attempt_no: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None]


class LeaderBusy(RuntimeError):
    pass


class PostgresJobs:
    def __init__(self, engine: AsyncEngine) -> None:
        self._leader: AsyncConnection | None = None
        self._leader_lock = asyncio.Lock()
        self._disconnected = True
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    @classmethod
    def connect(cls, url: str) -> "PostgresJobs":
        return cls(
            create_async_engine(
                url, pool_pre_ping=True, hide_parameters=True, connect_args={"timeout": 3}
            )
        )

    @asynccontextmanager
    async def leadership(self, on_loss: Callable[[], None] | None = None) -> AsyncIterator[None]:
        if self._leader is not None:
            raise LeaderBusy("A dispatcher is already active in this database schema")
        async with self.engine.connect() as connection:
            try:
                if not await connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtextextended(current_schema(), 3001))")
                ):
                    raise LeaderBusy("A dispatcher is already active in this database schema")
                await connection.commit()
                raw = (await connection.get_raw_connection()).driver_connection
                if raw is None or raw.is_closed():
                    raise DispatcherUnavailable("PostgreSQL leadership was lost")

                def disconnected(_: object) -> None:
                    self._disconnected = True
                    if on_loss is not None:
                        on_loss()

                self._leader = connection
                self._disconnected = False
                raw.add_termination_listener(disconnected)
                try:
                    yield
                finally:
                    raw.remove_termination_listener(disconnected)
            finally:
                if self._leader is connection:
                    self._leader = None
                    self._disconnected = True
                await connection.invalidate()

    def _owner(self) -> AsyncConnection:
        if self._disconnected or self._leader is None or self._leader.invalidated:
            raise DispatcherUnavailable("PostgreSQL leadership was lost")
        return self._leader

    @asynccontextmanager
    async def _execution_session(self) -> AsyncIterator[AsyncSession]:
        async with self._leader_lock:
            connection = self._owner()
            try:
                async with self.sessions(bind=connection) as session, session.begin():
                    yield session
            except DBAPIError as exc:
                if exc.connection_invalidated or self._disconnected:
                    raise DispatcherUnavailable("PostgreSQL leadership was lost") from exc
                if database_unavailable(exc):
                    raise TransientFailure("Database operation unavailable") from exc
                raise

    async def accept(self, submission: Submission) -> tuple[Submission, bool]:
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

    async def recover(self, max_attempts: int = 1) -> None:
        async with self._execution_session() as session:
            rows = await session.scalars(select(Attempt).where(Attempt.status == Status.RUNNING))
            for row in rows:
                saved = await session.get(SavedReport, row.job_id)
                execution = await session.get(Execution, (row.job_id, row.execution_no))
                now = utc_now()
                if execution is not None:
                    execution.finished_at = now
                    execution.status = Status.SUCCEEDED if saved else "interrupted"
                    execution.error_code = None if saved else "interrupted"
                row.error_code = None if saved else "interrupted"
                record_event(
                    row.snapshot(),
                    "recovered" if saved else "interrupted",
                    None if saved else "interrupted",
                )
                if saved is not None:
                    row.status, row.finished_at = Status.SUCCEEDED, now
                elif row.execution_no < max_attempts:
                    row.status, row.next_retry_at = Status.RETRY_WAIT, now
                else:
                    row.status, row.finished_at = Status.FAILED, now

    async def admit(self, work: Work, owner: str, key: str, capacity: int) -> AnalysisJob:
        self._owner()
        digest, analyzer, config = work.fingerprint
        async with self.sessions.begin() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 3002))")
            )
            self._owner()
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
                .where(Attempt.status.in_((Status.PENDING, Status.RUNNING, Status.RETRY_WAIT)))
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
            row = await session.get(Attempt, job.job_id)
            if row is not None:
                row.correlation_id = str(job.job_id)
                job = row.snapshot()
            return job

    async def claim(self) -> tuple[AnalysisJob, Work] | None:
        async with self._execution_session() as session:
            row = await session.scalar(
                select(Attempt)
                .where(
                    (Attempt.status == Status.PENDING)
                    | ((Attempt.status == Status.RETRY_WAIT) & (Attempt.next_retry_at <= utc_now()))
                )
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
            row.execution_no += 1
            row.finished_at, row.next_retry_at, row.error_code = None, None, None
            session.add(
                Execution(
                    job_id=row.job_id,
                    attempt_no=row.execution_no,
                    status=Status.RUNNING,
                    started_at=row.started_at,
                )
            )
            return row.snapshot(), work

    async def retry(
        self, job_id: UUID, code: str, next_retry_at: datetime, max_attempts: int
    ) -> None:
        async with self._execution_session() as session:
            row = await session.get_one(Attempt, job_id, with_for_update=True)
            if row.status != Status.RUNNING:
                return
            execution = await session.get_one(Execution, (job_id, row.execution_no))
            execution.status, execution.error_code = Status.FAILED, code
            execution.finished_at = utc_now()
            row.status = Status.RETRY_WAIT if row.execution_no < max_attempts else Status.FAILED
            row.error_code = code
            row.next_retry_at = next_retry_at if row.status == Status.RETRY_WAIT else None
            row.finished_at = None if row.status == Status.RETRY_WAIT else utc_now()

    async def ready(self) -> bool:
        try:
            self._owner()
            async with self.sessions() as session:
                await session.execute(select(Attempt.execution_no).limit(1))
                version = await session.scalar(text("SELECT version_num FROM alembic_version"))
                return bool(version == "0002_reliability")
        except (DBAPIError, DispatcherUnavailable):
            return False

    async def history(self, job_id: UUID) -> list[dict[str, object]]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(Execution).where(Execution.job_id == job_id).order_by(Execution.attempt_no)
            )
            return [
                {
                    "attempt_no": r.attempt_no,
                    "status": r.status,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "error_code": r.error_code,
                }
                for r in rows
            ]

    async def summary(self) -> dict[str, object]:
        async with self.sessions() as session:
            counts = await session.execute(
                select(Attempt.status, func.count()).group_by(Attempt.status)
            )
            duration = await session.scalar(
                select(
                    func.avg(
                        func.extract("epoch", Execution.finished_at - Execution.started_at) * 1000
                    )
                )
            )
            retries = await session.scalar(
                select(func.count()).select_from(Execution).where(Execution.attempt_no > 1)
            )
            return {
                "jobs_by_status": {status: count for status, count in counts},
                "mean_duration_ms": duration,
                "retry_count": retries,
            }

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
        try:
            async with self._execution_session() as session:
                row = await session.get(Attempt, job_id, with_for_update=True)
                if row is None:
                    raise KeyError(job_id)
                saved = await session.get(SavedReport, job_id)
                if saved is not None and status == Status.SUCCEEDED:
                    if report is None or saved.payload != json.loads(json.dumps(asdict(report))):
                        raise ReportRejected("Conflicting canonical report")
                    return
                if row.status != Status.RUNNING and not (
                    row.status in (Status.PENDING, Status.RETRY_WAIT) and status == Status.CANCELLED
                ):
                    return
                row.status, row.finished_at, row.error_code = status, utc_now(), code
                row.next_retry_at = None
                execution = await session.get(Execution, (job_id, row.execution_no))
                if execution is not None and execution.status == Status.RUNNING:
                    execution.status, execution.finished_at, execution.error_code = (
                        status,
                        row.finished_at,
                        code,
                    )
                if status == Status.SUCCEEDED:
                    if report is None:
                        raise ValueError("Missing report")
                    session.add(
                        SavedReport(
                            job_id=job_id, report_id=report.report_id, payload=asdict(report)
                        )
                    )
        except (DataError, IntegrityError) as exc:
            if status == Status.SUCCEEDED:
                raise ReportRejected("PostgreSQL rejected the report") from exc
            raise

    async def reports(self, submission_id: str) -> list[dict[str, object]]:
        async with self.sessions() as session:
            result = await session.scalars(
                select(SavedReport.payload)
                .join(Attempt)
                .where(Attempt.submission_id == submission_id)
                .order_by(Attempt.created_at, Attempt.job_id)
            )
            return list(result)
