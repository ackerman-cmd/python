import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field
from sqlalchemy.exc import DBAPIError

from school_lab.adapters.database_errors import DATABASE_UNAVAILABLE, database_unavailable
from school_lab.adapters.dto import StrictInput, SubmissionInput
from school_lab.application.jobs import (
    AnalysisJob,
    DispatcherUnavailable,
    KeyConflict,
    QueueFull,
    Runner,
)
from school_lab.application.submissions import Principal, SubmissionRequestError
from school_lab.backend_bootstrap import Settings as Settings
from school_lab.backend_bootstrap import build_backend
from school_lab.domain.models import AnalysisReport
from school_lab.interfaces.decisions import decision_router


class AnalysisRequest(StrictInput):
    analyzer_id: str = Field(default="length", min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[^\s\x00]+$")


class Receipt(StrictInput):
    submission_id: str
    submission_hash: str
    status: Literal["accepted", "duplicate"]


def build_api(settings: Settings, runner: Runner | None = None) -> FastAPI:
    backend = build_backend(settings) if runner is None else build_backend(settings, runner)
    service = backend.submissions
    app = FastAPI(title="School Lab · Анализ сдач", version="1.0.0", lifespan=backend.lifespan)
    bearer = HTTPBearer(auto_error=False)

    async def principal(
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Principal:
        user = settings.principals.get(auth.credentials) if auth else None
        if user is None:
            raise HTTPException(401, "invalid_token", headers={"WWW-Authenticate": "Bearer"})
        return user

    User = Annotated[Principal, Depends(principal)]
    app.include_router(decision_router(backend.decisions, principal))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(SubmissionRequestError)
    async def request_error(_: Request, exc: SubmissionRequestError) -> JSONResponse:
        statuses = {
            "not_found": 404,
            "submission_conflict": 409,
            "assignment_unavailable": 409,
            "invalid_submission_id": 422,
            "unknown_analyzer": 422,
        }
        return JSONResponse({"detail": exc.code}, status_code=statuses[exc.code])

    @app.exception_handler(DispatcherUnavailable)
    async def unavailable(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "dispatcher_unavailable"}, status_code=503)

    for error_type in DATABASE_UNAVAILABLE:
        app.add_exception_handler(error_type, unavailable)

    @app.exception_handler(DBAPIError)
    async def database_error(request: Request, exc: DBAPIError) -> JSONResponse:
        if database_unavailable(exc):
            return await unavailable(request, exc)
        logging.getLogger(__name__).error("PostgreSQL rejected a service operation")
        return JSONResponse({"detail": "storage_error"}, status_code=500)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/health/ready", responses={503: {}})
    async def ready() -> JSONResponse:
        if await backend.ready():
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.post(
        "/submissions",
        response_model=Receipt,
        status_code=201,
        responses={200: {"description": "Повтор той же версии"}, 409: {}},
    )
    async def submit(body: SubmissionInput, user: User, response: Response) -> Receipt:
        if not backend.dispatcher.ready:
            raise DispatcherUnavailable
        accepted = await service.accept(body.to_domain(), user)
        if accepted.status == "duplicate":
            response.status_code = 200
        return Receipt(
            submission_id=accepted.submission_id,
            submission_hash=accepted.submission_hash,
            status=accepted.status,
        )

    @app.post(
        "/submissions/{submission_id:path}/analysis",
        status_code=202,
        responses={404: {}, 409: {}, 429: {}, 503: {}},
    )
    async def enqueue(submission_id: str, body: AnalysisRequest, user: User) -> AnalysisJob:
        if not backend.dispatcher.ready:
            raise DispatcherUnavailable
        try:
            return await service.enqueue(
                submission_id, body.analyzer_id, body.idempotency_key, user
            )
        except KeyConflict:
            raise HTTPException(409, "idempotency_conflict") from None
        except QueueFull:
            raise HTTPException(429, "queue_full") from None

    @app.get("/jobs/{job_id}")
    async def status(job_id: UUID, user: User) -> AnalysisJob:
        return await service.job(job_id, user)

    @app.get("/submissions/{submission_id:path}/reports", response_model=list[AnalysisReport])
    async def reports(submission_id: str, user: User) -> list[dict[str, object]]:
        return await service.reports(submission_id, user)

    @app.post("/jobs/{job_id}/cancel", responses={503: {}})
    async def cancel(job_id: UUID, user: User) -> AnalysisJob:
        return await service.cancel(job_id, user)

    return app


def create_app() -> FastAPI:
    logger = logging.getLogger("school_lab.application.jobs")
    if not logger.hasHandlers():
        logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    return build_api(Settings.from_env())
