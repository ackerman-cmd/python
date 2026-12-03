from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from school_lab.adapters.dto import StrictInput
from school_lab.application.decisions import DecisionWorkflow
from school_lab.application.submissions import Principal
from school_lab.domain.decisions import DecisionFeedback, DecisionOutcome, TeacherDecision


class DecisionInput(StrictInput):
    outcome: DecisionOutcome
    rationale: str = Field(default="", max_length=4000)


def decision_router(
    service: DecisionWorkflow, principal: Callable[..., Awaitable[Principal]]
) -> APIRouter:
    router = APIRouter()
    User = Annotated[Principal, Depends(principal)]

    @router.post("/reports/{report_id}/decisions", status_code=201)
    async def decide(report_id: str, body: DecisionInput, user: User) -> TeacherDecision:
        try:
            return await service.decide(report_id, body.outcome, body.rationale, user)
        except ValueError:
            raise HTTPException(422, "invalid_decision") from None

    @router.get("/reports/{report_id}/decisions")
    async def history(report_id: str, user: User) -> list[TeacherDecision]:
        return await service.history(report_id, user)

    @router.get("/reports/{report_id}/feedback")
    async def feedback(report_id: str, user: User) -> list[DecisionFeedback]:
        return await service.feedback(report_id, user)

    return router
