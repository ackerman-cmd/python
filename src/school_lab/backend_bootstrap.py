import asyncio
import json
import logging
import math
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, TypeAdapter
from sqlalchemy.exc import DBAPIError

from school_lab.adapters.database import LeaderBusy, PostgresJobs
from school_lab.adapters.database_errors import DATABASE_UNAVAILABLE, database_unavailable
from school_lab.adapters.decision_records import PostgresDecisions
from school_lab.adapters.dto import StrictInput
from school_lab.adapters.process_runner import run_process
from school_lab.application.decisions import DecisionWorkflow
from school_lab.application.jobs import Dispatcher, DispatcherUnavailable, Runner, Work
from school_lab.application.retry import RetryPolicy, TransientFailure
from school_lab.application.submissions import Principal, SubmissionWorkflow
from school_lab.bootstrap import build_application, load_assignments
from school_lab.domain.models import AnalysisReport, Assignment

_RECOVERABLE = (*DATABASE_UNAVAILABLE, DispatcherUnavailable, TransientFailure, LeaderBusy)


class PrincipalConfig(StrictInput):
    role: Literal["student", "teacher"]
    subject: str = Field(min_length=1)
    assignments: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Settings:
    database_url: str
    principals: dict[str, Principal]
    assignments: dict[str, Assignment]
    concurrency_limit: int = 3
    queue_limit: int = 20
    timeout: float = 30
    delay: float = 0
    config_version: str = "1"
    retry_policy: RetryPolicy = RetryPolicy()

    @classmethod
    def from_env(cls) -> "Settings":
        auth = Path(os.environ["LAB3_AUTH_FILE"]).read_text(encoding="utf-8")
        users = TypeAdapter(dict[str, PrincipalConfig]).validate_python(json.loads(auth))
        return cls(
            os.environ["LAB3_DATABASE_URL"],
            {key: Principal(u.role, u.subject, tuple(u.assignments)) for key, u in users.items()},
            load_assignments(Path(os.getenv("LAB3_ASSIGNMENTS", "data/assignments.json"))),
            int(os.getenv("LAB3_CONCURRENCY", "3")),
            int(os.getenv("LAB3_QUEUE", "20")),
            float(os.getenv("LAB3_TIMEOUT", "30")),
            float(os.getenv("LAB3_DELAY_SECONDS", "0")),
            os.getenv("LAB3_CONFIG_VERSION", "1"),
            RetryPolicy(
                max_attempts=int(os.getenv("LAB4_MAX_ATTEMPTS", "3")),
                base_delay=float(os.getenv("LAB4_BACKOFF_BASE", "0.2")),
                max_delay=float(os.getenv("LAB4_BACKOFF_CAP", "2")),
            ),
        )


@dataclass
class Backend:
    store: PostgresJobs
    dispatcher: Dispatcher
    submissions: SubmissionWorkflow
    decisions: DecisionWorkflow

    async def ready(self) -> bool:
        try:
            async with asyncio.timeout(2):
                return self.dispatcher.ready and await self.store.ready()
        except (*DATABASE_UNAVAILABLE, DBAPIError, DispatcherUnavailable):
            return False

    @asynccontextmanager
    async def lifespan(self, _: object) -> AsyncIterator[None]:
        stopped, initialized = asyncio.Event(), asyncio.Event()
        wake = self.dispatcher.recovery_needed

        async def supervise() -> None:
            while not stopped.is_set():
                wake.clear()
                try:
                    async with self.store.leadership(on_loss=wake.set):
                        if not await self.store.ready():
                            raise DispatcherUnavailable("Database schema is unavailable")
                        await self.dispatcher.start()
                        initialized.set()
                        try:
                            if not stopped.is_set():
                                await wake.wait()
                        finally:
                            await self.dispatcher.close(interrupted=not stopped.is_set())
                except (*_RECOVERABLE, DBAPIError) as error:
                    if isinstance(error, DBAPIError) and not database_unavailable(error):
                        raise
                    logging.getLogger(__name__).warning("PostgreSQL dispatcher unavailable")
                initialized.set()
                if not stopped.is_set():
                    try:
                        await asyncio.wait_for(stopped.wait(), timeout=1)
                    except TimeoutError:
                        pass

        supervisor = asyncio.create_task(supervise())
        startup = asyncio.create_task(initialized.wait())
        try:
            await asyncio.wait(
                (supervisor, startup), timeout=2, return_when=asyncio.FIRST_COMPLETED
            )
            if supervisor.done():
                supervisor.result()
            yield
        finally:
            stopped.set()
            wake.set()
            startup.cancel()
            try:
                await supervisor
            finally:
                await self.store.engine.dispose()


def build_backend(settings: Settings, runner: Runner = run_process) -> Backend:
    if not math.isfinite(settings.delay) or settings.delay < 0:
        raise ValueError("LAB3_DELAY_SECONDS must be finite and nonnegative")
    core = build_application({"config_version": settings.config_version})
    store = PostgresJobs.connect(settings.database_url)

    async def analyze(work: Work) -> AnalysisReport:
        if settings.delay:
            await asyncio.sleep(settings.delay)
        return await runner(work)

    dispatcher = Dispatcher(
        store,
        analyze,
        concurrency_limit=settings.concurrency_limit,
        queue_limit=settings.queue_limit,
        timeout=settings.timeout,
        retry_policy=settings.retry_policy,
    )
    submissions = SubmissionWorkflow(
        store, dispatcher, core.registry, settings.assignments, core.config_version
    )
    return Backend(
        store, dispatcher, submissions, DecisionWorkflow(PostgresDecisions(store.engine))
    )
