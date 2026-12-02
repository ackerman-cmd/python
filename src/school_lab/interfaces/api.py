"""FastAPI facade for the single-dispatcher Backend trajectory."""

import asyncio
import json
import math
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, TypeAdapter

from school_lab.adapters.database import PostgresJobs
from school_lab.adapters.dto import StrictInput, SubmissionInput
from school_lab.adapters.process_runner import run_process
from school_lab.application.jobs import (
    AnalysisJob,
    Dispatcher,
    KeyConflict,
    QueueFull,
    Runner,
    Work,
)
from school_lab.bootstrap import build_application, load_assignments
from school_lab.domain.hashing import stable_hash, submission_hash
from school_lab.domain.models import AnalysisReport, Assignment, Submission


class Principal(StrictInput):
    role: Literal["student", "teacher"]
    subject: str = Field(min_length=1)
    assignments: list[str] = Field(default_factory=list)

    def sees(self, submission: Submission) -> bool:
        if self.role == "student":
            return self.subject == submission.student_id
        return submission.assignment_id in self.assignments


class AnalysisRequest(StrictInput):
    analyzer_id: str = Field(default="length", min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[^\s\x00]+$")


class Receipt(StrictInput):
    submission_id: str
    submission_hash: str
    status: Literal["accepted", "duplicate"]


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
        return cls(
            os.environ["LAB3_DATABASE_URL"],
            TypeAdapter(dict[str, Principal]).validate_python(json.loads(auth)),
            load_assignments(Path(os.getenv("LAB3_ASSIGNMENTS", "data/assignments.json"))),
            int(os.getenv("LAB3_CONCURRENCY", "3")),
            int(os.getenv("LAB3_QUEUE", "20")),
            float(os.getenv("LAB3_TIMEOUT", "30")),
            float(os.getenv("LAB3_DELAY_SECONDS", "0")),
            os.getenv("LAB3_CONFIG_VERSION", "1"),
        )


def build_api(settings: Settings, runner: Runner = run_process) -> FastAPI:
    if not math.isfinite(settings.delay) or settings.delay < 0:
        raise ValueError("LAB3_DELAY_SECONDS must be finite and nonnegative")
    store = PostgresJobs.connect(settings.database_url)
    core = build_application({"config_version": settings.config_version})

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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with store.leadership():
                await dispatcher.start()
                try:
                    yield
                finally:
                    await dispatcher.close()
        finally:
            await store.engine.dispose()

    app = FastAPI(title="School Lab · Анализ сдач", version="3", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    def principal(
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Principal:
        user = settings.principals.get(auth.credentials) if auth else None
        if user is None:
            raise HTTPException(401, "invalid_token", headers={"WWW-Authenticate": "Bearer"})
        return user

    type_user = Annotated[Principal, Depends(principal)]

    async def accessible(submission_id: str, user: Principal) -> Submission:
        if "\x00" in submission_id or len(submission_id.encode()) > 512:
            raise HTTPException(404, "not_found")
        try:
            value = await store.submission(submission_id)
        except KeyError:
            raise HTTPException(404, "not_found") from None
        if not user.sees(value):
            raise HTTPException(404, "not_found")
        return value

    async def visible_job(job_id: UUID, user: Principal) -> AnalysisJob:
        try:
            job = await dispatcher.status(job_id)
        except KeyError:
            raise HTTPException(404, "not_found") from None
        await accessible(job.submission_id, user)
        return job

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: object, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.post(
        "/submissions",
        response_model=Receipt,
        status_code=201,
        responses={200: {"description": "Повтор той же версии"}, 409: {}},
    )
    async def submit(body: SubmissionInput, user: type_user, response: Response) -> Receipt:
        value = body.to_domain()
        if not user.sees(value) or value.assignment_id not in settings.assignments:
            raise HTTPException(404, "not_found")
        if len(value.submission_id.encode()) > 512 or "\x00" in value.submission_id:
            raise HTTPException(422, "invalid_submission_id")
        original, created = await store.accept(value)
        if not user.sees(original):
            raise HTTPException(404, "not_found")
        if value != original:
            raise HTTPException(409, "submission_conflict")
        if not created:
            response.status_code = 200
        return Receipt(
            submission_id=value.submission_id,
            submission_hash=submission_hash(original),
            status="accepted" if created else "duplicate",
        )

    @app.post(
        "/submissions/{submission_id:path}/analysis",
        status_code=202,
        responses={404: {}, 409: {}, 429: {}},
    )
    async def enqueue(submission_id: str, body: AnalysisRequest, user: type_user) -> AnalysisJob:
        value = await accessible(submission_id, user)
        if body.analyzer_id not in core.registry.names:
            raise HTTPException(422, "unknown_analyzer")
        assignment = settings.assignments.get(value.assignment_id)
        if assignment is None:
            raise HTTPException(409, "assignment_unavailable")
        analyzer = core.registry.create(body.analyzer_id)
        work = Work(
            value, core.context(assignment), analyzer.analyzer_id, analyzer.analyzer_version
        )
        try:
            return await dispatcher.enqueue(
                work, stable_hash([user.role, user.subject]), body.idempotency_key
            )
        except KeyConflict:
            raise HTTPException(409, "idempotency_conflict") from None
        except QueueFull:
            raise HTTPException(429, "queue_full") from None

    @app.get("/jobs/{job_id}")
    async def status(job_id: UUID, user: type_user) -> AnalysisJob:
        return await visible_job(job_id, user)

    @app.get("/submissions/{submission_id:path}/reports", response_model=list[AnalysisReport])
    async def reports(submission_id: str, user: type_user) -> list[dict[str, object]]:
        await accessible(submission_id, user)
        return await store.reports(submission_id)

    @app.post("/jobs/{job_id}/cancel")
    async def cancel(job_id: UUID, user: type_user) -> AnalysisJob:
        await visible_job(job_id, user)
        return await dispatcher.cancel(job_id)

    return app


def create_app() -> FastAPI:
    """Uvicorn factory. Read local settings only when the server starts."""
    return build_api(Settings.from_env())
