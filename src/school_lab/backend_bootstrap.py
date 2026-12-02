import asyncio
import json
import math
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, TypeAdapter

from school_lab.adapters.database import PostgresJobs
from school_lab.adapters.dto import StrictInput
from school_lab.adapters.process_runner import run_process
from school_lab.application.jobs import Dispatcher, DispatcherUnavailable, Runner, Work
from school_lab.application.submissions import Principal, SubmissionWorkflow
from school_lab.bootstrap import build_application, load_assignments
from school_lab.domain.models import AnalysisReport, Assignment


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
        )


@dataclass
class Backend:
    store: PostgresJobs
    dispatcher: Dispatcher
    submissions: SubmissionWorkflow

    @asynccontextmanager
    async def lifespan(self, _: object) -> AsyncIterator[None]:
        stop = asyncio.Event()

        async def shutdown() -> None:
            await stop.wait()
            try:
                await self.dispatcher.close()
            except DispatcherUnavailable:
                # A new lock owner will recover the interrupted attempts.
                pass

        try:
            async with self.store.leadership(on_loss=stop.set):
                await self.dispatcher.start()
                supervisor = asyncio.create_task(shutdown())
                try:
                    yield
                finally:
                    stop.set()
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
    )
    submissions = SubmissionWorkflow(
        store, dispatcher, core.registry, settings.assignments, core.config_version
    )
    return Backend(store, dispatcher, submissions)
